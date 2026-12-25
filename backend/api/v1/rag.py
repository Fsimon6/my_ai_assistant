from fastapi import APIRouter, UploadFile, File, HTTPException, Depends, Form, Request
from pydantic import BaseModel
from typing import Any, Dict, List, Optional
from dataclasses import dataclass
from enum import Enum
from contextlib import AsyncExitStack
import asyncio
import json
import os
import logging
from datetime import date, datetime
from decimal import Decimal

from backend.config.settings import settings
from backend.services.rag_service import RAGStreamCloseError, get_rag_service
from backend.services.conversation_service import (
    conversation_service, SOURCE_RAG, SOURCE_EXCEL,
    get_conversation_lock, get_conversation_pair_generation,
    get_conversation_pair_lock,
)
from backend.services.document_service import save_uploaded_file
from backend.excel import store as excel_store
from backend.utils.auth import get_current_active_user
from backend.utils.provider_errors import (
    classify_llm_error,
    classify_upload_error,
    log_classified,
)
from backend.models.user import User


router = APIRouter(prefix='/api/v1/rag', tags=['RAG'])
logger = logging.getLogger(__name__)


class PersistStatus(str, Enum):
    """对话消息持久化结果的显式状态。"""
    NOT_REQUIRED = 'not_required'
    SAVED = 'saved'
    FAILED = 'failed'


@dataclass(frozen=True)
class PersistResult:
    """持久化结果；message_id 仅在 SAVED 时存在。"""
    status: PersistStatus
    message_id: Optional[int] = None


class _ConversationResolutionError(RuntimeError):
    """Conversation 初始化失败；调用方必须 fail-closed。"""


def _error_event(message: str) -> str:
    """生成与现有前端协议兼容的 SSE error 帧。"""
    return json.dumps({
        'type': 'error',
        'error': message,
        'timestamp': datetime.now().isoformat(),
    }) + '\n'


class QueryRequest(BaseModel):
    """查询请求体（与前端 ragApi.queryDocument POST 体一致）"""
    query: str
    stream: bool = False
    context_count: int = 3
    character_id: Optional[str] = None  # 可选：传入则使用角色专属 model+api_key（与 /speak/stream 一致）
    document_id: Optional[str] = None  # 可选：限定只在该文档内检索（按文档查询/预览）


class QueryWithHistoryRequest(BaseModel):
    """带历史查询请求体（与前端 ragApi.queryWithHistory POST 体一致）"""
    query: str
    history: List[dict] = []
    stream: bool = False
    context_count: int = 3
    character_id: Optional[str] = None  # 可选：传入则使用角色专属 model+api_key
    document_id: Optional[str] = None  # 可选：限定只在该文档内检索
    # S17-C：仅 regenerate 时提供；两者必须同时出现，后端会做归属/角色/来源校验。
    target_user_message_id: Optional[int] = None
    target_assistant_message_id: Optional[int] = None


@router.post('/upload')
async def upload_document(
    request: Request = None,
    file: UploadFile = File(...),
    metadata: Optional[str] = Form(None),
    current_user: User = Depends(get_current_active_user)
):
    """上传并处理文档（需登录；文档归属当前用户）"""
    try:
        # 验证文件类型（普通文档 + 表格文件）。
        # 先做不依赖外部服务的基础校验，避免非法扩展名触发 RAG/Chroma 初始化。
        allowed_types = ['.pdf', '.txt', '.docx', '.md', '.xlsx', '.xls', '.csv', '.tsv']
        file_ext = '.' + file.filename.split('.')[-1] if '.' in file.filename else ''

        if file_ext.lower() not in allowed_types:
            raise HTTPException(
                status_code=400,
                detail=f'不支持的文件类型。支持的类型：{",".join(allowed_types)}'
            )

        # RagService 构造本身已不再初始化 LLM/Chroma；此处只为后续处理取得轻量实例。
        rag_service = get_rag_service()

        # 保存文件
        file_path = await save_uploaded_file(file)

        # 原始文件名与大小（用于文档列表展示，服务端强制写入 metadata，避免只存临时名）
        original_filename = file.filename
        file_size = 0
        try:
            file_size = os.path.getsize(file_path)
        except OSError:
            file_size = 0

        # 解析元数据：表单 metadata 优先，兼容旧调用方的查询参数 metadata。
        # 表单未提供（None）时才回退到 ?metadata=；显式空表单值仍按表单值处理。
        metadata_value = metadata
        if metadata_value is None and request is not None:
            metadata_value = request.query_params.get('metadata')
        parsed_metadata = {}
        if metadata_value:
            try:
                parsed_metadata = json.loads(metadata_value)
            except Exception:
                parsed_metadata = {'custom_metadata': metadata_value}

        # 处理文档（归属当前用户，用于向量隔离）
        result = await rag_service.process_and_store_document(
            file_path,
            parsed_metadata,
            user_id=current_user.id,
            original_filename=original_filename,
            file_size=file_size
        )

        if result['success']:
            index_message = result.get('index_message') or ''
            response = {
                'success': True,
                'message': index_message or '文档处理成功',
                'document_id': result['document_id'],
                'chunk_ids': result.get('chunk_ids'),
                'filename': result['filename'],
                'total_chunks': result['total_chunks'],
                'doc_kind': result.get('doc_kind', 'document'),
                'partial': bool(result.get('partial', False)),
            }
            # 表格文件（Phase 1A）附加 Representation / 索引状态信息
            if result.get('doc_kind') == 'excel':
                response.update({
                    'local_status': result.get('local_status', 'ready'),
                    'index_status': result.get('index_status'),
                    'index_error_code': result.get('index_error_code', ''),
                    'file_type': result.get('file_type'),
                    'sheet_count': result.get('sheet_count'),
                    'total_rows': result.get('total_rows'),
                    'sheets': result.get('sheets'),
                    'parse_ms': result.get('parse_ms'),
                    'warnings': result.get('warnings'),
                })
            return response
        else:
            # 稳定性补丁：不再统一 500 + 原始 provider 文本。
            # rag_service 已把失败分类为 (error_code, message, http_status)，
            # 这里原样透出，前端据此展示可理解的原因（不泄露密钥/provider 细节）。
            classified = classify_upload_error(result.get('error'))
            error_code = result.get('error_code') or classified.error_code
            message = result.get('message') or classified.message
            status = int(result.get('http_status') or classified.http_status or 500)
            logger.warning(
                '上传失败：error_code=%s filename=%s detail=%s',
                error_code, original_filename, classified.detail,
            )
            raise HTTPException(
                status_code=status,
                detail={'error_code': error_code, 'message': message},
            )

    except HTTPException:
        raise
    except Exception as e:
        # 兜底：走同一套分类，绝不把 provider 原始内容直接回给前端
        classified = classify_upload_error(e)
        logger.error('上传文档失败：error_code=%s detail=%s',
                     classified.error_code, classified.detail)
        raise HTTPException(
            status_code=classified.http_status,
            detail=classified.to_response(),
        )


@router.post('/query')
async def query_document(
    req: QueryRequest,
    current_user: User = Depends(get_current_active_user)
):
    """查询文档（需登录；按当前用户隔离向量检索与缓存）"""
    try:
        rag_service = get_rag_service()

        # 解析角色级模型（可选）：传入 character_id 时按归属用户取出 model+api_key 覆盖全局默认
        char_model, char_api_key = None, None
        if req.character_id:
            from backend.services.character_service import character_service
            character = character_service.get_character(req.character_id, current_user.id)
            if character is None:
                raise HTTPException(status_code=404, detail='角色不存在')
            char_model = character.model
            char_api_key = character.api_key

        if req.stream:
            async def generate():
                full_response = ''
                sources = []
                error = {}
                rag_stream = rag_service.rag_query(
                    query=req.query,
                    context_count=req.context_count,
                    stream=True,
                    user_id=current_user.id,
                    model=char_model,
                    api_key=char_api_key,
                    document_id=req.document_id,
                    sources_out=sources,
                    error_out=error,
                )
                stream_error = None
                try:
                    async for chunk in rag_stream:
                        full_response += chunk
                        yield json.dumps({
                            'type': 'chunk',
                            'content': chunk,
                            'timestamp': datetime.now().isoformat()
                        }) + '\n'
                except RAGStreamCloseError as close_error:
                    stream_error = close_error
                    yield _error_event('RAG 流清理失败：%s' % close_error)
                    return
                except BaseException as stream_exc:
                    stream_error = stream_exc
                    raise
                finally:
                    try:
                        await rag_stream.aclose()
                    except Exception as close_exc:
                        if stream_error is None:
                            raise
                        logger.warning(
                            '关闭 RAG 查询流失败（保留原始异常）：%s: %s',
                            type(close_exc).__name__, close_exc)

                # 错误时只发送兼容现有协议的 error 帧，不再发送 complete。
                if error:
                    yield json.dumps({
                        'type': 'error',
                        'error': error.get('error') or 'RAG 查询失败',
                        'timestamp': datetime.now().isoformat()
                    }) + '\n'
                    return

                # 与普通 Chat 流式协议保持一致：末尾补 complete 帧
                yield json.dumps({
                    'type': 'complete',
                    'content': full_response,
                    'sources': sources,
                    'timestamp': datetime.now().isoformat()
                }) + '\n'

            # 延迟导入，避免 backend.main <-> backend.api.v1.rag 的模块级循环依赖。
            from backend.main import _construct_owned_streaming_response
            stream_generator = generate()
            return await _construct_owned_streaming_response(
                stream_generator,
                media_type='application/x-ndjson',
                headers={
                    'Cache-Control': 'no-cache',
                    'X-Accel-Buffering': 'no'
                }
            )
        else:
            response_text = ''
            sources = []
            error = {}
            async for chunk in rag_service.rag_query(
                query=req.query,
                context_count=req.context_count,
                stream=False,
                user_id=current_user.id,
                model=char_model,
                api_key=char_api_key,
                document_id=req.document_id,
                sources_out=sources,
                error_out=error,
            ):
                response_text += chunk

            return {
                'success': True,
                'response': response_text,
                'sources': sources,
                'query': req.query,
                'timestamp': datetime.now().isoformat()
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f'查询失败：{e}')
        raise HTTPException(
            status_code=500,
            detail=f'查询失败：{str(e)}'
        )


def _resolve_rag_conversation_id(
        character_id: Optional[str],
        user_id: int,
        *,
        fail_closed: bool = False,
) -> Optional[int]:
    """RAG 链路定位（或创建）当前对话 id，供聊天记录持久化复用。

    与 ``main.py:/speak/stream`` 使用同一个 conversation_service，不复制业务逻辑。
    - ``character_id`` 缺失（None / 空串）→ 返回 None：调用方跳过持久化，
      保持本端点原有的“无副作用”行为，向后兼容直接调用 API 的场景。
    - ``character_id`` 非法（非整数）→ 返回 None，不抛错。
    - 数据库侧异常 → ``fail_closed=True`` 时抛出
      ``_ConversationResolutionError``；默认兼容旧调用方并返回 None。
    """
    if not character_id:
        return None
    try:
        character_id_int = int(character_id)
    except (TypeError, ValueError):
        logger.warning('RAG 对话记录：character_id 非法，跳过持久化：%r', character_id)
        return None
    try:
        conversation_id = conversation_service.get_or_create_conversation_id(
            user_id, character_id_int)
    except Exception as e:
        logger.warning('RAG 对话记录初始化失败：%s', e)
        if fail_closed:
            raise _ConversationResolutionError(
                'RAG 对话记录初始化失败') from e
        return None
    if conversation_id is None:
        logger.warning('RAG 对话记录初始化失败：未返回 conversation id')
        if fail_closed:
            raise _ConversationResolutionError('RAG 对话记录初始化失败')
        return None
    return conversation_id


@router.post('/query-with-history')
async def query_with_history(
        req: QueryWithHistoryRequest,
        current_user: User = Depends(get_current_active_user)
):
    """带历史记录的查询（需登录；按当前用户隔离向量检索）"""
    try:
        rag_service = get_rag_service()

        # 解析角色级模型（可选）：传入 character_id 时按归属用户取出 model+api_key 覆盖全局默认
        char_model, char_api_key = None, None
        if req.character_id:
            from backend.services.character_service import character_service
            character = character_service.get_character(req.character_id, current_user.id)
            if character is None:
                raise HTTPException(status_code=404, detail='角色不存在')
            char_model = character.model
            char_api_key = character.api_key

        # 在 endpoint admission 捕获生命周期代号；generator 只能使用该值。
        admitted_character_id = None
        admitted_pair_generation = None
        if req.character_id:
            try:
                admitted_character_id = int(req.character_id)
            except (TypeError, ValueError):
                admitted_character_id = None
            if admitted_character_id is not None:
                admitted_pair_generation = get_conversation_pair_generation(
                    current_user.id, admitted_character_id)

        # ===== 对话历史持久化（与 main.py:/speak/stream 同一策略）=====
        # character_id 缺失时 conv_id 为 None → 全部跳过，保持旧行为（向后兼容）。
        # 失败时只标记当前 user 消息 failed，不写 assistant 失败占位。
        target_user_id = req.target_user_message_id
        target_assistant_id = req.target_assistant_message_id
        has_target_user = target_user_id is not None
        has_target_assistant = target_assistant_id is not None
        if has_target_user != has_target_assistant:
            raise HTTPException(status_code=400, detail='regenerate 目标消息参数不完整')

        character_id_int = admitted_character_id
        regenerate_target = None
        if has_target_user:
            if not req.character_id:
                raise HTTPException(status_code=400, detail='regenerate 缺少角色')
            try:
                character_id_int = int(req.character_id)
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail='regenerate 角色无效')
            if req.stream:
                regenerate_target = conversation_service.get_regenerate_target(
                    current_user.id,
                    character_id_int,
                    target_user_id,
                    target_assistant_id,
                    SOURCE_RAG,
                )
                if regenerate_target is None or regenerate_target['user_content'] != req.query:
                    raise HTTPException(status_code=400, detail='regenerate 目标消息无效或不属于当前会话')
                conv_id = regenerate_target['conversation_id']
            else:
                # non-stream regenerate 目标解析延迟到 pair lock + generation guard 之后。
                conv_id = None
        else:
            # streaming/non-stream 都延迟到取得 pair lock 并通过 generation guard 后再解析/创建。
            conv_id = None

        effective_model = char_model if (char_model and char_api_key) else settings.LLM_MODEL
        history_for_rag = req.history

        def _persist_message(role: str, content: str) -> PersistResult:
            """写入一条对话记录，并区分无需持久化、成功和失败。"""
            if conv_id is None:
                return PersistResult(PersistStatus.NOT_REQUIRED)
            if not content:
                # 有 conversation 时，空内容不能伪装成“已保存”。
                logger.warning('RAG %s 消息内容为空，跳过持久化', role)
                return PersistResult(PersistStatus.FAILED)
            try:
                message_id = conversation_service.append_message(
                    conv_id, role, content, effective_model,
                    meta_info={'source': SOURCE_RAG},
                )
                if message_id is None:
                    logger.warning('保存 RAG 对话记录失败：%s 消息未返回 ID', role)
                    return PersistResult(PersistStatus.FAILED)
                return PersistResult(PersistStatus.SAVED, message_id)
            except Exception as pe:
                logger.warning('保存 RAG 对话记录失败：%s', pe)
                return PersistResult(PersistStatus.FAILED)

        def _mark_failed(message_id: Optional[int], assistant_saved: bool = False) -> None:
            if conv_id is None or message_id is None or assistant_saved:
                return
            try:
                conversation_service.mark_message_failed(
                    message_id, conv_id, current_user.id)
            except Exception as me:
                logger.warning('标记 RAG 失败消息异常（忽略）：%s', me)

        if req.stream:
            async def generate():
                nonlocal conv_id
                full_response = ''
                sources = []
                error = {}
                assistant_saved = False
                user_message_id = None
                pair_lock = None
                pair_lock_acquired = False
                conv_lock = None
                conv_lock_acquired = False
                stream_history = history_for_rag

                try:
                    if admitted_pair_generation is not None:
                        pair_lock = get_conversation_pair_lock(
                            current_user.id, admitted_character_id)
                        await pair_lock.acquire()
                        pair_lock_acquired = True

                        # 必须使用 endpoint admission 捕获值，不得在 generator 内重新读取。
                        if admitted_pair_generation != get_conversation_pair_generation(
                                current_user.id, admitted_character_id):
                            yield _error_event('对话已被清空，请重新发送')
                            return

                        # 通过 generation guard 后才允许解析/创建 Conversation。
                        if conv_id is None:
                            try:
                                conv_id = _resolve_rag_conversation_id(
                                    req.character_id, current_user.id,
                                    fail_closed=True)
                            except _ConversationResolutionError:
                                yield _error_event('保存对话记录初始化失败')
                                return

                        if conv_id is not None and admitted_character_id is not None:
                            conv_lock = get_conversation_lock(conv_id)
                            await conv_lock.acquire()
                            conv_lock_acquired = True

                            if not conversation_service.conversation_exists(
                                    conv_id, current_user.id, admitted_character_id):
                                yield _error_event('对话已被清空，请重新发送')
                                return

                            try:
                                if regenerate_target is not None:
                                    stream_history = conversation_service.get_history(
                                        conv_id,
                                        exclude_sources=[SOURCE_EXCEL],
                                        before_message_id=regenerate_target['user_id'],
                                    )
                                else:
                                    stream_history = conversation_service.get_history(
                                        conv_id, exclude_sources=[SOURCE_EXCEL])
                            except Exception as he:
                                logger.warning('读取 RAG 服务端历史失败，使用空历史：%s', he)
                                stream_history = []

                    if regenerate_target is not None:
                        query_text = regenerate_target['user_content']
                    else:
                        user_result = _persist_message('user', req.query)
                        if user_result.status is PersistStatus.FAILED:
                            yield _error_event('保存用户消息失败')
                            return
                        user_message_id = user_result.message_id
                        query_text = req.query

                    try:
                        rag_stream = rag_service.query_with_history(
                            query=query_text,
                            history=stream_history,
                            context_count=req.context_count,
                            user_id=current_user.id,
                            model=char_model,
                            api_key=char_api_key,
                            document_id=req.document_id,
                            sources_out=sources,
                            error_out=error,
                        )
                        stream_error = None
                        try:
                            async for chunk in rag_stream:
                                full_response += chunk
                                yield json.dumps({
                                    'type': 'chunk',
                                    'content': chunk,
                                    'timestamp': datetime.now().isoformat()
                                }) + '\n'
                        except RAGStreamCloseError as close_error:
                            stream_error = close_error
                            _mark_failed(user_message_id, assistant_saved)
                            yield _error_event('RAG 流清理失败：%s' % close_error)
                            return
                        except BaseException as stream_exc:
                            stream_error = stream_exc
                            raise
                        finally:
                            try:
                                await rag_stream.aclose()
                            except Exception as close_exc:
                                if stream_error is None:
                                    raise
                                logger.warning(
                                    '关闭 RAG 带历史流失败（保留原始异常）：%s: %s',
                                    type(close_exc).__name__, close_exc)

                        if error:
                            _mark_failed(user_message_id, assistant_saved)
                            yield json.dumps({
                                'type': 'error',
                                'error': error.get('error') or 'RAG 查询失败',
                                'timestamp': datetime.now().isoformat()
                            }) + '\n'
                            return

                        # 流式完整结束后写一次 AI 回复（不按 chunk 写库）。
                        # regenerate：只更新原 assistant；首次：INSERT 新 assistant。
                        if regenerate_target is not None:
                            if not full_response:
                                yield _error_event('重新生成结果为空')
                                return
                            try:
                                replaced = conversation_service.replace_assistant_message(
                                    current_user.id,
                                    character_id_int,
                                    conv_id,
                                    regenerate_target['user_id'],
                                    regenerate_target['assistant_id'],
                                    SOURCE_RAG,
                                    regenerate_target['assistant_content'],
                                    full_response,
                                    effective_model,
                                )
                            except Exception as replace_error:
                                logger.warning('更新 RAG regenerate 原助手消息失败：%s', replace_error)
                                yield _error_event('更新原助手消息失败')
                                return
                            if not replaced:
                                yield _error_event('更新原助手消息失败或目标已变更')
                                return
                            assistant_saved = True
                        else:
                            # 只有真实 SAVED 才能设置 assistant_saved 并发送 complete。
                            assistant_result = _persist_message('assistant', full_response)
                            if assistant_result.status is PersistStatus.FAILED:
                                _mark_failed(user_message_id, assistant_saved)
                                yield _error_event('保存助手消息失败')
                                return
                            assistant_saved = assistant_result.status is PersistStatus.SAVED

                        # 与普通 Chat 流式协议保持一致：末尾补 complete 帧（携带完整内容）
                        yield json.dumps({
                            'type': 'complete',
                            'content': full_response,
                            'sources': sources,
                            'timestamp': datetime.now().isoformat()
                        }) + '\n'
                    except (asyncio.CancelledError, GeneratorExit):
                        # 只处理取消/生成器关闭；不把 KeyboardInterrupt/SystemExit 当作请求失败。
                        _mark_failed(user_message_id, assistant_saved)
                        raise
                finally:
                    if conv_lock_acquired and conv_lock is not None:
                        try:
                            conv_lock.release()
                        except Exception:
                            pass
                        finally:
                            conv_lock_acquired = False
                    if pair_lock_acquired and pair_lock is not None:
                        try:
                            pair_lock.release()
                        except Exception:
                            pass
                        finally:
                            pair_lock_acquired = False

            # 延迟导入，避免 backend.main <-> backend.api.v1.rag 的模块级循环依赖。
            from backend.main import _construct_owned_streaming_response
            stream_generator = generate()
            return await _construct_owned_streaming_response(
                stream_generator,
                media_type='application/x-ndjson',
                headers={
                    'Cache-Control': 'no-cache',
                    'X-Accel-Buffering': 'no'
                }
            )
        else:
            response_text = ''
            sources = []
            error = {}
            user_message_id = None

            async with AsyncExitStack() as stack:
                if admitted_pair_generation is not None:
                    pair_lock = get_conversation_pair_lock(
                        current_user.id, admitted_character_id)
                    await stack.enter_async_context(pair_lock)

                    if admitted_pair_generation != get_conversation_pair_generation(
                            current_user.id, admitted_character_id):
                        return {
                            'success': False,
                            'response': '',
                            'sources': [],
                            'error': '对话已被清空，请重新发送',
                            'query': req.query,
                            'timestamp': datetime.now().isoformat()
                        }

                    if regenerate_target is None and has_target_user:
                        if not req.character_id:
                            raise HTTPException(status_code=400, detail='regenerate 缺少角色')
                        try:
                            character_id_int = int(req.character_id)
                        except (TypeError, ValueError):
                            raise HTTPException(status_code=400, detail='regenerate 角色无效')
                        regenerate_target = conversation_service.get_regenerate_target(
                            current_user.id,
                            character_id_int,
                            target_user_id,
                            target_assistant_id,
                            SOURCE_RAG,
                        )
                        if regenerate_target is None or regenerate_target['user_content'] != req.query:
                            raise HTTPException(
                                status_code=400,
                                detail='regenerate 目标消息无效或不属于当前会话')
                        conv_id = regenerate_target['conversation_id']
                    elif regenerate_target is None:
                        try:
                            conv_id = _resolve_rag_conversation_id(
                                req.character_id, current_user.id,
                                fail_closed=True)
                        except _ConversationResolutionError:
                            return {
                                'success': False,
                                'response': response_text,
                                'sources': [],
                                'error': '保存对话记录初始化失败',
                                'query': req.query,
                                'timestamp': datetime.now().isoformat()
                            }

                    if conv_id is not None and admitted_character_id is not None:
                        await stack.enter_async_context(get_conversation_lock(conv_id))
                        if not conversation_service.conversation_exists(
                                conv_id, current_user.id, admitted_character_id):
                            return {
                                'success': False,
                                'response': '',
                                'sources': [],
                                'error': '对话已被清空，请重新发送',
                                'query': req.query,
                                'timestamp': datetime.now().isoformat()
                            }
                        try:
                            if regenerate_target is not None:
                                history_for_rag = conversation_service.get_history(
                                    conv_id,
                                    exclude_sources=[SOURCE_EXCEL],
                                    before_message_id=regenerate_target['user_id'],
                                )
                            else:
                                history_for_rag = conversation_service.get_history(
                                    conv_id, exclude_sources=[SOURCE_EXCEL])
                        except Exception as he:
                            logger.warning('读取 RAG 服务端历史失败，使用空历史：%s', he)
                            history_for_rag = []

                if regenerate_target is not None:
                    query_text = regenerate_target['user_content']
                else:
                    user_result = _persist_message('user', req.query)
                    if user_result.status is PersistStatus.FAILED:
                        return {
                            'success': False,
                            'response': response_text,
                            'sources': [],
                            'error': '保存用户消息失败',
                            'query': req.query,
                            'timestamp': datetime.now().isoformat()
                        }
                    user_message_id = user_result.message_id
                    query_text = req.query

                try:
                    async for chunk in rag_service.query_with_history(
                        query=query_text,
                        history=history_for_rag,
                        context_count=req.context_count,
                        user_id=current_user.id,
                        model=char_model,
                        api_key=char_api_key,
                        document_id=req.document_id,
                        sources_out=sources,
                        error_out=error,
                    ):
                        response_text += chunk
                    if error:
                        _mark_failed(user_message_id)
                        return {
                            'success': False,
                            'response': response_text,
                            'sources': [],
                            'error': error.get('error') or 'RAG 查询失败',
                            'query': req.query,
                            'timestamp': datetime.now().isoformat()
                        }
                    if regenerate_target is not None:
                        if not response_text:
                            return {
                                'success': False,
                                'response': response_text,
                                'sources': [],
                                'error': '重新生成结果为空',
                                'query': req.query,
                                'timestamp': datetime.now().isoformat()
                            }
                        replaced = conversation_service.replace_assistant_message(
                            current_user.id,
                            character_id_int,
                            conv_id,
                            regenerate_target['user_id'],
                            regenerate_target['assistant_id'],
                            SOURCE_RAG,
                            regenerate_target['assistant_content'],
                            response_text,
                            effective_model,
                        )
                        if not replaced:
                            return {
                                'success': False,
                                'response': response_text,
                                'sources': [],
                                'error': '更新原助手消息失败或目标已变更',
                                'query': req.query,
                                'timestamp': datetime.now().isoformat()
                            }
                    else:
                        assistant_result = _persist_message('assistant', response_text)
                        if assistant_result.status is PersistStatus.FAILED:
                            _mark_failed(user_message_id)
                            return {
                                'success': False,
                                'response': response_text,
                                'sources': [],
                                'error': '保存助手消息失败',
                                'query': req.query,
                                'timestamp': datetime.now().isoformat()
                            }
                except (asyncio.CancelledError, GeneratorExit):
                    _mark_failed(user_message_id)
                    raise

                return {
                    'success': True,
                    'response': response_text,
                    'sources': sources,
                    'query': req.query,
                    'timestamp': datetime.now().isoformat()
                }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f'带历史查询失败：{e}')
        raise HTTPException(
            status_code=500,
            detail=f'查询失败：{str(e)}'
        )


@router.get('/collection-info')
async def get_collection_info(
    current_user: User = Depends(get_current_active_user)
):
    """获取向量数据库信息（需登录）"""
    try:
        from backend.services.vector_service import get_vector_store_manager
        vector_store = get_vector_store_manager()
        info = vector_store.get_collection_info()

        return {
            'success': True,
            'collection_info': info,
            'timestamp': datetime.now().isoformat()
        }

    except Exception as e:
        logger.error(f'获取集合信息失败：{e}')
        raise HTTPException(
            status_code=500,
            detail=f'获取集合信息失败：{str(e)}'
        )


class DeleteDocumentsRequest(BaseModel):
    """删除文档请求体（DELETE 携带 JSON 体）"""
    document_ids: List[str]


@router.delete('/documents')
async def delete_documents(
    req: DeleteDocumentsRequest,
    current_user: User = Depends(get_current_active_user)
):
    """删除文档（需登录；仅删除归属当前用户的文档）。

    Excel 本地文档必须先确认向量删除完成（或可靠记录为从未开始写入），
    才允许删除本地 artifacts；任何无法确认的步骤都会返回 partial，不虚报完全成功。
    """
    try:
        from backend.services.vector_service import get_vector_store_manager
        from backend.excel import duck as duck_engine

        deleted_vectors = 0
        cleaned_artifacts = 0
        released_resources = 0
        deleted_documents = 0
        failed_document_ids: List[str] = []
        warnings: List[str] = []
        any_vector_failure = False
        any_local_failure = False
        vector_store = None
        vector_store_error = None

        def _get_vector_store():
            nonlocal vector_store, vector_store_error
            if vector_store is not None:
                return vector_store
            if vector_store_error is not None:
                raise vector_store_error
            try:
                vector_store = get_vector_store_manager()
                return vector_store
            except Exception as exc:  # noqa: BLE001
                vector_store_error = exc
                raise

        for doc_id in req.document_ids:
            representation = excel_store.load_representation(doc_id, user_id=current_user.id)
            meta = excel_store.load_meta(doc_id) if representation is not None else None

            if representation is not None:
                # 新代码可靠记录 false 时，文档从未开始向量写入；不必初始化 Chroma。
                vector_write_started = (meta or {}).get('vector_write_started')
                needs_vector_delete = vector_write_started is not False
                vector_confirmed = True
                vector_deleted = 0

                if needs_vector_delete:
                    try:
                        vs = _get_vector_store()
                        vector_deleted = await vs.delete_documents(
                            [doc_id], user_id=current_user.id, strict=True
                        )
                        deleted_vectors += vector_deleted
                    except Exception as e:  # noqa: BLE001
                        any_vector_failure = True
                        logger.warning('删除 Excel 文档向量失败：document_id=%s %s', doc_id, e)
                        warnings.append(f'文档 {doc_id} 的向量删除失败，已保留本地文件')
                        failed_document_ids.append(doc_id)
                        vector_confirmed = False

                if vector_confirmed:
                    if excel_store.delete_artifacts(doc_id):
                        cleaned_artifacts += 1
                        deleted_documents += 1
                        try:
                            if duck_engine.release_document(doc_id):
                                released_resources += 1
                        except Exception as re:  # noqa: BLE001
                            logger.warning('释放 DuckDB 文档资源失败：document_id=%s %s', doc_id, re)
                    else:
                        any_local_failure = True
                        failed_document_ids.append(doc_id)
                        warnings.append(f'文档 {doc_id} 的本地文件删除失败')
                continue

            # 非 Excel / 无本地 representation：按原有文档生命周期只删向量。
            try:
                vs = _get_vector_store()
                deleted = await vs.delete_documents(
                    [doc_id], user_id=current_user.id, strict=True
                )
                deleted_vectors += deleted
                # 0 条也可能是越权 / 不存在；不能把“无可删向量”计成删除了文档。
                if deleted:
                    deleted_documents += 1
            except Exception as e:  # noqa: BLE001
                any_vector_failure = True
                logger.warning('删除文档向量失败：document_id=%s %s', doc_id, e)
                warnings.append(f'文档 {doc_id} 的向量删除失败')
                failed_document_ids.append(doc_id)

        partial = any_vector_failure or any_local_failure
        message = (
            '部分文档未完成删除' if partial
            else ('文档删除成功' if deleted_documents else '未删除任何归属于当前用户的文档')
        )
        return {
            'success': not partial,
            'partial': partial,
            'message': message,
            'delete_ids': req.document_ids,
            # 保持既有字段：deleted_count 历史含义 = 实际删除的向量数。
            'deleted_count': deleted_vectors,
            'deleted_vectors': deleted_vectors,
            'deleted_documents_count': deleted_documents,
            'deleted_artifacts': cleaned_artifacts,
            'released_duckdb_resources': released_resources,
            'vector_delete_confirmed': not any_vector_failure,
            'local_delete_confirmed': not any_local_failure,
            'failed_document_ids': failed_document_ids,
            'warnings': warnings,
            'timestamp': datetime.now().isoformat()
        }

    except Exception as e:
        logger.error(f'删除文档失败：{e}')
        raise HTTPException(
            status_code=500,
            detail=f'删除文档失败：{str(e)}'
        )


@router.post('/documents/{document_id}/retry-index')
async def retry_excel_index(
    document_id: str,
    current_user: User = Depends(get_current_active_user)
):
    """显式重试本地 Excel 的语义索引。

    仅允许当前用户拥有、index_failed、vector_write_started 明确为 false、
    且本地原始文件和 representation 完整的文档。最终资格以服务层锁内检查为准。
    """
    try:
        result = await get_rag_service().retry_excel_index(
            document_id=document_id,
            user_id=current_user.id,
        )
        http_status = int(result.get('http_status') or 200)
        if http_status >= 400:
            raise HTTPException(
                status_code=http_status,
                detail={
                    'error_code': result.get('error_code') or 'INDEX_RETRY_NOT_ALLOWED',
                    'message': result.get('message') or '当前文档不满足重试条件。',
                },
            )
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error('Excel 索引重试失败 document_id=%s：%s', document_id, e)
        raise HTTPException(
            status_code=500,
            detail={
                'error_code': 'INDEX_RETRY_INTERNAL_ERROR',
                'message': '索引重试失败，请稍后重试。',
            },
        )


@router.get('/documents')
async def list_documents(
    current_user: User = Depends(get_current_active_user)
):
    """列出当前用户的文档。

    普通文档继续以 Chroma 为来源；Excel 以本地 catalog/meta 为权威来源。
    Chroma 不可用时仍返回本地 Excel，并通过 partial/warnings 明确列表不完整。
    """
    warnings: List[str] = []
    chroma_docs: List[Dict[str, Any]] = []
    excel_docs: List[Dict[str, Any]] = []
    chroma_ok = True
    catalog_ok = True

    # Chroma 部分单独捕获，不能连同本地 catalog 一起跳过。
    try:
        from backend.services.vector_service import get_vector_store_manager
        vector_store = get_vector_store_manager()
        chroma_docs = vector_store.list_user_documents(
            user_id=current_user.id,
            strict=True,
        )
    except Exception as e:
        chroma_ok = False
        logger.error('列出普通文档失败（Chroma 不可用）：%s', e)
        warnings.append('语义索引列表暂时不可用，普通文档列表可能不完整')

    try:
        excel_docs = excel_store.list_excel_catalog(
            user_id=current_user.id,
            max_docs=None,
            include_legacy_marker=True,
        )
    except Exception as e:
        catalog_ok = False
        logger.error('列出 Excel 本地文档失败：%s', e)
        warnings.append('本地 Excel 文档列表暂时不可用')

    merged: Dict[str, Dict[str, Any]] = {}
    chroma_ids = set()
    catalog_ids = set()
    for doc in chroma_docs:
        doc_id = doc.get('document_id')
        if not doc_id:
            continue
        chroma_ids.add(doc_id)
        merged[doc_id] = dict(doc)

    for local_doc in excel_docs:
        doc_id = local_doc.get('document_id')
        if not doc_id:
            continue
        catalog_ids.add(doc_id)
        # 私有兼容标记只用于区分“旧 meta 完全缺字段”和“显式 unknown”。
        legacy_missing = bool(local_doc.pop('_legacy_index_status_missing', False))
        existing = merged.get(doc_id)
        if existing:
            # Excel 本地元数据是文件存在性/大小/状态的权威来源；
            # Chroma 提供实际 chunk 计数（若本地 meta 尚未更新时作为补充）。
            merged_doc = dict(existing)
            merged_doc.update(local_doc)
            if existing.get('chunks') and not local_doc.get('chunks'):
                merged_doc['chunks'] = existing['chunks']
            if existing.get('size') and not local_doc.get('size'):
                merged_doc['size'] = existing['size']
            if legacy_missing:
                merged_doc['_legacy_index_status_missing'] = True
            merged[doc_id] = merged_doc
        else:
            merged_doc = dict(local_doc)
            if legacy_missing:
                merged_doc['_legacy_index_status_missing'] = True
            merged[doc_id] = merged_doc

    for doc_id, doc in merged.items():
        # 兼容标记属于内部实现细节，必须在返回前移除，绝不进入公开 API。
        legacy_missing = bool(doc.pop('_legacy_index_status_missing', False))
        if doc.get('kind') != 'excel':
            continue
        status = doc.get('index_status')
        if not status:
            # 只有完全没有状态来源的旧 Chroma Excel 记录才允许旧兼容推断。
            doc['index_status'] = 'indexed' if doc_id in chroma_ids else 'unknown'
        elif status == 'unknown' and legacy_missing:
            # meta 真正缺失 index_status 的旧文档，才可按 Chroma 存在推断；
            # 显式 unknown / 旧 indexing 归一后的 unknown 一律保持 unknown。
            doc['index_status'] = 'indexed' if doc_id in chroma_ids else 'unknown'
        doc.setdefault('local_available', doc_id in catalog_ids)

    docs = list(merged.values())
    partial = not chroma_ok or not catalog_ok
    return {
        'success': True,
        'documents': docs,
        'total': len(docs),
        'partial': partial,
        'warnings': warnings,
        'timestamp': datetime.now().isoformat(),
    }


@router.get('/documents/{document_id}')
async def get_document(
    document_id: str,
    current_user: User = Depends(get_current_active_user)
):
    """获取单个文档的全部分块内容（需登录；仅返回归属当前用户的文档，供预览/查看原文）

    无需新增数据库表，直接基于 Chroma 向量（已含 document_id + user_id + chunk_index）。
    """
    try:
        from backend.services.vector_service import get_vector_store_manager
        vector_store = get_vector_store_manager()
        chunks = await vector_store.get_document_chunks(document_id, user_id=current_user.id)
        if not chunks:
            raise HTTPException(status_code=404, detail='文档不存在或无权访问')
        return {
            'success': True,
            'document_id': document_id,
            'chunks': chunks,
            'total': len(chunks),
            'timestamp': datetime.now().isoformat()
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f'获取文档内容失败：{e}')
        raise HTTPException(
            status_code=500,
            detail=f'获取文档内容失败：{str(e)}'
        )


@router.get('/excel/{document_id}/preview')
async def get_excel_preview(
    document_id: str,
    sheet_index: int = 0,
    limit: int = 20,
    current_user: User = Depends(get_current_active_user)
):
    """Excel 基础预览（Phase 1A）

    - 数据来源：上传时落盘的 Unified Representation（representation.json），
      绝不在预览时重新解析原始文件 / 不重新 read_excel；
    - 用户隔离：按 document_id 读取后强制校验 representation.user_id == 当前用户，
      不匹配一律返回 404（不泄露文档是否存在）；
    - 返回：文件信息 + Sheet 列表 + 当前 Sheet 的列名 + 前 limit 行数据。
    """
    # 参数收敛，避免异常入参
    limit = max(1, min(int(limit), 200))
    try:
        representation = excel_store.load_representation(document_id, user_id=current_user.id)
        if representation is None:
            raise HTTPException(status_code=404, detail='表格文档不存在或无权访问')

        if sheet_index < 0 or sheet_index >= representation.sheet_count:
            sheet_index = 0

        sheet = representation.sheet_by_index(sheet_index)
        if sheet is None:
            raise HTTPException(status_code=404, detail='Sheet 不存在')

        preview_rows = sheet.rows[:limit]
        return {
            'success': True,
            'document_id': representation.document_id,
            'filename': representation.filename,
            'file_type': representation.file_type,
            'parser': representation.parser,
            'sheet_count': representation.sheet_count,
            'total_rows': representation.total_rows,
            'parse_ms': representation.parse_ms,
            'sheets': representation.sheets_meta(),
            'active_sheet': {
                'sheet_index': sheet.sheet_index,
                'sheet_name': sheet.sheet_name,
                'row_count': sheet.row_count,
                'column_count': sheet.column_count,
                'header_mode': sheet.header_mode,
                'header_rows_excel': sheet.header_rows_excel,
                'header_depth': sheet.header_depth,
                'excel_range': sheet.excel_range,
                'columns': [c.to_dict() for c in sheet.columns],
                'column_names': sheet.column_names,
                'rows': preview_rows,
                'row_excel_numbers': sheet.row_excel_numbers[:len(preview_rows)],
                'preview_limit': limit,
                'preview_count': len(preview_rows),
                'truncated': sheet.row_count > len(preview_rows),
                'warnings': sheet.warnings,
            },
            'warnings': representation.warnings,
            'timestamp': datetime.now().isoformat(),
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f'Excel 预览失败：{e}')
        raise HTTPException(status_code=500, detail=f'Excel 预览失败：{str(e)}')


class ExcelFilterRequest(BaseModel):
    """单个筛选条件（Phase 1B + Phase 2）

    operator 白名单：eq | neq | gt | gte | lt | lte | contains
    （gt/gte/lt/lte 需要数值；contains 需要非空字符串）
    """
    column: str
    operator: str = 'eq'
    value: Optional[Any] = None


class ExcelQueryRequestBody(BaseModel):
    """结构化查询请求体（Phase 1B + Phase 2）

    - 数据源为 representation.json（非 Chroma、非原始 Excel 重解析）
    - sheet_index 与 sheet_name 同时提供且冲突时返回 400
    - match_mode 本轮仅支持 'and'
    - engine（Phase 2）：auto（默认，优先 DuckDB）| duckdb | python。
      仅供排障与差分验证使用；SQL 始终由 Python 生成，不接受任何 SQL 文本入参。
    """
    sheet_index: Optional[int] = None
    sheet_name: Optional[str] = None
    columns: Optional[List[str]] = None
    filters: List[ExcelFilterRequest] = []
    match_mode: str = 'and'
    limit: int = 50
    offset: int = 0
    engine: str = 'auto'


@router.post('/excel/{document_id}/query')
async def query_excel_document(
    document_id: str,
    req: ExcelQueryRequestBody,
    current_user: User = Depends(get_current_active_user)
):
    """Excel 结构化查询（Phase 1B + Phase 2）

    支持：Sheet 定位 / 单列多列投影 / eq 等值 / neq 不等 / gt·gte·lt·lte 数值范围 /
         contains 包含 / AND 多条件 / limit-offset 分页 / Excel 原始行号与 Range 来源。

    执行引擎：默认 DuckDB（Python 构造受控 SQL，值全部参数绑定）；
             不可用时回退到 Phase 1B 的 Python 引擎。
    不涉及：LLM、Chroma、统计聚合（COUNT/SUM/GROUP BY/SORT 均不支持）。
    用户隔离：按 document_id 读取 representation 后强制校验 user_id，不匹配返回 404。
    """
    from backend.excel import engine as excel_engine
    from backend.excel.query import ExcelQueryError

    try:
        representation = excel_store.load_representation(document_id, user_id=current_user.id)
        if representation is None:
            raise HTTPException(status_code=404, detail='表格文档不存在或无权访问')

        payload = req.model_dump() if hasattr(req, 'model_dump') else req.dict()
        engine_name = payload.pop('engine', 'auto')
        result, engine_used = excel_engine.run_structured_query(
            representation, payload, engine=engine_name
        )

        return {
            'success': True,
            'filename': representation.filename,
            'file_type': representation.file_type,
            'engine': engine_used,
            **result.to_dict(),
            'timestamp': datetime.now().isoformat(),
        }
    except HTTPException:
        raise
    except ExcelQueryError as e:
        # 领域错误：明确 code + 可读 message + 结构化 details（供前端消歧/提示）
        raise HTTPException(status_code=e.status, detail=e.to_dict())
    except Exception as e:
        logger.error(f'Excel 结构化查询失败：{e}')
        raise HTTPException(status_code=500, detail=f'Excel 结构化查询失败：{str(e)}')


class ExcelAggregateRequestBody(BaseModel):
    """统计请求体（Phase 3A）

    operation: count | sum | avg | min | max
    - count 时 column 必须为空（COUNT(*) = 命中行数；不实现 COUNT(DISTINCT)）；
    - sum/avg/min/max 必须给 column，且该列必须可数值化（否则明确报错）。
    group_by（Phase 3B）：分组字段数组（最多 3 列）。
    - 为空 -> 单值统计（Phase 3A 语义）；
    - 非空 -> 分组统计（GROUP BY），返回每个分组一行。
    order_by / order_dir / top_n（Phase 3C）：排序 + TOP-N，只作用于分组结果。
    - order_by：'aggregate_value'（按统计值）或某个分组列名（固定枚举，非法值直接 400）；
    - order_dir：'asc' | 'desc'（缺省：聚合值->desc，分组字段->asc）；
    - top_n：1~200（**必须有排序依据**，否则 400）；LIMIT 在 GROUP BY/ORDER BY 之后生效；
    - 排序键相同的分组由 Python 自动追加分组字段升序作为 tie-breaker（结果稳定可复现）。
    filters 与 Phase 2 完全一致（eq/neq/gt/gte/lt/lte/contains，多条件 AND）。
    engine 仅供排障/差分验证：auto（默认，优先 DuckDB）| duckdb | python。
    """
    sheet_index: Optional[int] = None
    sheet_name: Optional[str] = None
    operation: str = 'count'
    column: Optional[str] = None
    group_by: List[str] = []
    order_by: Optional[str] = None
    order_dir: Optional[str] = None
    top_n: Optional[int] = None
    filters: List[ExcelFilterRequest] = []
    match_mode: str = 'and'
    engine: str = 'auto'


@router.post('/excel/{document_id}/aggregate')
async def aggregate_excel_document(
    document_id: str,
    req: ExcelAggregateRequestBody,
    current_user: User = Depends(get_current_active_user)
):
    """Excel 基础统计（Phase 3A）：COUNT / SUM / AVG / MIN / MAX

    - 统计值 100% 由 DuckDB 计算（Python 构造受控 SELECT；筛选值全部参数绑定）；
    - 空值与非数值单元格不计入，也不当作 0；命中行无有效数值时返回 value=null 并说明；
    - 目标列整表都不可数值化 -> 明确报错（绝不返回看起来像数字的错值）；
    - 返回完整来源信息：filename / sheet / operation / column / filters / matched_rows /
      匹配的 Excel 行号与区间。
    用户隔离：按 document_id 读取 representation 后强制校验 user_id，不匹配返回 404。
    """
    from backend.excel import engine as excel_engine
    from backend.excel.query import ExcelQueryError

    try:
        representation = excel_store.load_representation(document_id, user_id=current_user.id)
        if representation is None:
            raise HTTPException(status_code=404, detail='表格文档不存在或无权访问')

        payload = req.model_dump() if hasattr(req, 'model_dump') else req.dict()
        engine_name = payload.pop('engine', 'auto')
        result, engine_used = excel_engine.run_aggregate(
            representation, payload, engine=engine_name
        )

        return {
            'success': True,
            'filename': representation.filename,
            'file_type': representation.file_type,
            'engine': engine_used,
            **result.to_dict(),
            'timestamp': datetime.now().isoformat(),
        }
    except HTTPException:
        raise
    except ExcelQueryError as e:
        raise HTTPException(status_code=e.status, detail=e.to_dict())
    except Exception as e:
        logger.error(f'Excel 统计失败：{e}')
        raise HTTPException(status_code=500, detail=f'Excel 统计失败：{str(e)}')


# ============================================================================
# 第 3 项「结果与可解释性」：Excel 历史快照（assistant 消息的 meta_info['excel']）
# ============================================================================
#: 历史快照 schema 版本：前端按版本号决定能否恢复卡片；未知版本 -> 回退纯文字展示
EXCEL_HISTORY_SCHEMA_VERSION = 1

#: 历史快照里每类结果保留的最大行数（与 NL 查询的 limit 上限一致，不额外凭空收紧）。
#: 超出时截断并置 history_truncated=True，前端必须显式提示，绝不假装结果完整。
EXCEL_HISTORY_MAX_ROWS = 500

#: 相邻 P2（2026-09-29）：``matched_row_runs`` 系列是**可选增量字段**（全部命中行的真实
#: 最大连续段），旧快照缺字段时前端不显示该行；schema_version 保持 1，无 migration、不回填。
_RESULT_KEYS = ('offset', 'limit', 'returned_count', 'total_matches', 'total_rows_in_sheet',
                'has_more', 'next_offset', 'sheet_index', 'sheet_name',
                'matched_row_runs', 'matched_row_run_count', 'matched_row_runs_truncated')
#: 相邻 P2（2026-09-29）：``matched_row_runs`` 系列 = 命中行的**真实最大连续段**
#: （单值统计 / 分组统计 / multi_step 第 1 步共用同一折叠函数），替代只看首末行号的包络表达。
#: 三者都是 **schema v1 的可选增量字段**：旧快照缺失时卡片/叙述自动回退既有包络文案。
_ROW_RUN_KEYS = ('matched_row_runs', 'matched_row_run_count', 'matched_row_runs_truncated')
_AGG_KEYS = ('operation', 'operation_label', 'column', 'column_index', 'column_letter',
             # Stage 2：指标列的可读显示名（schema v1 可选增量字段；旧快照缺失即回退 column）
             'column_display_name',
             'column_numeric_in_sheet', 'value', 'value_display', 'matched_rows', 'numeric_rows',
             'empty_rows', 'non_numeric_rows', 'total_rows_in_sheet', 'row_excel_spans',
             'sheet_index', 'sheet_name', 'definition') + _ROW_RUN_KEYS
_GROUP_KEYS = ('kind', 'operation', 'operation_label', 'column', 'column_index', 'column_letter',
               # Stage 2：同上（分组统计卡片「操作（列）」/ 值标签使用）
               'column_display_name',
               'column_numeric_in_sheet', 'total_groups', 'returned_groups', 'top_n', 'order_by',
               'order_by_column', 'order_by_label', 'order_dir', 'order_dir_label', 'sorted',
               'sort_description', 'truncated_by_top_n', 'matched_rows', 'total_rows_in_sheet',
               'row_excel_spans', 'sheet_index', 'sheet_name', 'definition') + _ROW_RUN_KEYS
#: multi_step 的 step 白名单 = 分组结果键 + 步骤专有键。
#: 第 3 项 P2：G1 需要 ``row_excel_spans``（已在 _GROUP_KEYS 中）、``row_excel_truncated``；
#: G2 需要 ``numeric_rows``（**第 2 步输入中可数值化的个数**，由执行器用与求值同一条数值化
#: 规则算出，不在前端重算）。二者都是 **schema v1 的可选增量字段**（旧快照缺失即降级显示）。
_STEP_KEYS = _GROUP_KEYS + ('type', 'source', 'source_text', 'input_rows', 'numeric_rows',
                            'row_excel_truncated')
_ROW_KEYS = ('group_key', 'group_display', 'value', 'value_display', 'matched_rows',
             'numeric_rows', 'empty_rows', 'non_numeric_rows', 'group')
_MULTISTEP_KEYS = ('kind', 'engine', 'filename', 'sheet_index', 'sheet_name', 'definition',
                   'max_steps', 'step_count', 'value', 'value_display')


def _json_safe(value: Any) -> Any:
    """把任意结果递归转换成**标准 JSON 可序列化**的值（绝不使用 pickle / eval / repr）。"""
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(v) for v in value]
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if hasattr(value, 'item'):          # numpy 标量（若有）
        try:
            return _json_safe(value.item())
        except Exception:
            pass
    return str(value)


def _history_columns(columns: Any) -> List[Dict[str, Any]]:
    """列清单 / 分组列的展示所需子集（保留 dtype / 列字母等解释性字段）。"""
    out: List[Dict[str, Any]] = []
    for col in (columns or []):
        if not isinstance(col, dict):
            continue
        out.append({k: col.get(k) for k in
                    ('name', 'index', 'excel_column', 'excel_column_letter', 'dtype',
                     'semantic_type', 'non_empty', 'null_count', 'header_row_excel',
                     # Stage 2（NEW-2）：列的可读**显示名**（schema v1 的可选增量字段；
                     # 旧快照缺失时前端自动回退真实列名 name，历史卡片因此同样可读）。
                     'display_name')
                    if k in col})
    return out


def _history_filters(filters: Any) -> List[Dict[str, Any]]:
    """筛选条件子集（前端 formatFilters 依赖 column/resolved_column/operator/value）。"""
    out: List[Dict[str, Any]] = []
    for f in (filters or []):
        if not isinstance(f, dict):
            continue
        out.append({k: f.get(k) for k in ('column', 'resolved_column', 'operator', 'value')
                    if k in f})
    return out


def _cap_rows(rows: Any) -> tuple:
    """按上限截断行（返回 (rows, truncated)）。"""
    items = list(rows or [])
    if len(items) > EXCEL_HISTORY_MAX_ROWS:
        return items[:EXCEL_HISTORY_MAX_ROWS], True
    return items, False


def _history_group_rows(rows: Any) -> tuple:
    capped, truncated = _cap_rows(rows)
    return ([{k: r.get(k) for k in _ROW_KEYS if isinstance(r, dict) and k in r}
             for r in capped], truncated)


def _history_step_payload(step: Any) -> tuple:
    """第 1 步 / 第 2 步的展示子集（含分组列、行、排序/TOP-N、来源与口径）。"""
    if not isinstance(step, dict):
        return None, False
    rows, truncated = _history_group_rows(step.get('rows'))
    payload = {k: step.get(k) for k in _STEP_KEYS if k in step}
    payload['group_by'] = _history_columns(step.get('group_by'))
    payload['rows'] = rows
    payload['applied_filters'] = _history_filters(
        step.get('applied_filters') or step.get('filters'))
    payload['filters'] = _history_filters(step.get('filters'))
    if 'calculation' in step:
        payload['calculation'] = step.get('calculation')
    return payload, truncated


def build_excel_history_snapshot(outcome: Any) -> Optional[Dict[str, Any]]:
    """把一次 Excel 查询的**展示所需**结构化结果整理为历史快照（versioned / JSON-safe）。

    ⚠️ 白名单提取，**绝不**把整个 outcome 原样落库。明确排除：
      * new_context / new_aggregate_context / new_analysis_context（实时执行状态，历史只读展示）；
      * intent / turn / statistical_guard 等内部解析细节；
      * 任何 provider / model 密钥、prompt、原始报文。

    返回 None 表示本轮没有可展示的结构化结果（澄清 / 报错 / not_excel）→ 不写该键，
    历史消息保持纯文字摘要（旧历史即此行为）。
    """
    if not isinstance(outcome, dict):
        return None
    kind = ''
    payload: Optional[Dict[str, Any]] = None
    truncated = False

    r = outcome.get('result')
    a = outcome.get('aggregate')
    g = outcome.get('group_aggregate')
    m = outcome.get('multi_step')
    if r is not None:
        kind = 'result'
        rows, truncated = _cap_rows(r.get('rows'))
        payload = {k: r.get(k) for k in _RESULT_KEYS if k in r}
        payload['columns'] = _history_columns(r.get('columns'))
        payload['rows'] = rows
        payload['row_excel_numbers'] = list(r.get('row_excel_numbers') or [])[:len(rows)] \
            if truncated else list(r.get('row_excel_numbers') or [])
        payload['row_ranges'] = list(r.get('row_ranges') or [])[:len(rows)] \
            if truncated else list(r.get('row_ranges') or [])
        payload['applied_filters'] = _history_filters(
            r.get('applied_filters') or r.get('filters'))
        payload['filters'] = _history_filters(r.get('filters'))
        for k in ('calculation', 'calc_filter'):
            if k in r:
                payload[k] = r.get(k)
    elif a is not None:
        kind = 'aggregate'
        payload = {k: a.get(k) for k in _AGG_KEYS if k in a}
        payload['row_excel_numbers'] = list(a.get('row_excel_numbers') or [])[
            :EXCEL_HISTORY_MAX_ROWS]
        payload['applied_filters'] = _history_filters(a.get('applied_filters') or a.get('filters'))
        payload['filters'] = _history_filters(a.get('filters'))
        if 'calculation' in a:
            payload['calculation'] = a.get('calculation')
    elif g is not None:
        kind = 'group_aggregate'
        rows, truncated = _history_group_rows(g.get('rows'))
        payload = {k: g.get(k) for k in _GROUP_KEYS if k in g}
        payload['group_by'] = _history_columns(g.get('group_by'))
        payload['rows'] = rows
        payload['row_excel_numbers'] = list(g.get('row_excel_numbers') or [])[
            :EXCEL_HISTORY_MAX_ROWS]
        payload['applied_filters'] = _history_filters(g.get('applied_filters') or g.get('filters'))
        payload['filters'] = _history_filters(g.get('filters'))
        if 'calculation' in g:
            payload['calculation'] = g.get('calculation')
    elif m is not None:
        kind = 'multi_step'
        s1, t1 = _history_step_payload(m.get('step1'))
        s2, _t2 = _history_step_payload(m.get('step2'))
        payload = {k: m.get(k) for k in _MULTISTEP_KEYS if k in m}
        payload['step1'] = s1
        payload['step2'] = s2
        payload['step2_input_values'] = list(m.get('step2_input_values') or [])[
            :EXCEL_HISTORY_MAX_ROWS]
        plan = m.get('plan') if isinstance(m.get('plan'), dict) else None
        if plan is not None:
            payload['plan'] = {
                'max_steps': plan.get('max_steps'),
                'steps': [{k: s.get(k) for k in
                           ('type', 'operation', 'column', 'group_by', 'order_by', 'order_dir',
                            'top_n') if isinstance(s, dict) and k in s}
                          for s in (plan.get('steps') or [])],
            }
        truncated = bool(t1)
    if payload is None:
        return None

    doc = outcome.get('document') if isinstance(outcome.get('document'), dict) else {}
    sh = outcome.get('sheet') if isinstance(outcome.get('sheet'), dict) else {}
    snapshot = {
        'schema_version': EXCEL_HISTORY_SCHEMA_VERSION,
        'kind': kind,
        'document': {
            'document_id': doc.get('document_id') or payload.get('document_id'),
            'filename': doc.get('filename') or payload.get('filename'),
        },
        'sheet': {
            'sheet_index': sh.get('sheet_index', payload.get('sheet_index')),
            'sheet_name': sh.get('sheet_name') or payload.get('sheet_name'),
        },
        'engine': outcome.get('engine'),
        'inherited_from': outcome.get('inherited_from', ''),
        'relaxed_filters': list(outcome.get('relaxed_filters') or []),
        'continued': bool(outcome.get('continued', False)),
        'history_truncated': bool(truncated),
        'payload': payload,
    }
    return _json_safe(snapshot)


def build_excel_turn_meta(snapshot: Any) -> Dict[str, Any]:
    """Excel 轮次的 meta_info 组装（``source`` 恒为 ``'excel'``）。

    ⚠️ 契约（2026-09-28 修复双层包裹）：
      * ``snapshot`` 必须是 ``build_excel_history_snapshot(outcome)`` 的返回值**本体**
        （即 ``{schema_version, kind, document, sheet, payload, …}``）；
      * 调用方**不得**再自行包一层 ``{'excel': snapshot}`` —— 包装只在本函数做一次；
      * 传入 ``None`` -> meta 只有 ``source``（旧历史行为，前端回退纯文字）。
    """
    meta: Dict[str, Any] = {'source': SOURCE_EXCEL}
    if snapshot:
        meta['excel'] = snapshot
    return meta


def persist_excel_turn(conv_id: Optional[int], role: str, content: str, model: str,
                       snapshot: Any = None) -> None:
    """写入一条 Excel 表格查询对话记录（**生产唯一写入口**，端点与契约测试共用）。

    ``snapshot`` 语义同上：快照本体，包装由 ``build_excel_turn_meta`` 统一完成。
    任何失败只记日志、绝不冒泡（保存失败不得影响查询响应）。
    """
    if conv_id is None or not content:
        return
    try:
        conversation_service.append_message(
            conv_id, role, content, model, meta_info=build_excel_turn_meta(snapshot))
    except Exception as pe:
        logger.warning('保存表格查询对话记录失败（忽略）：%s', pe)


class ExcelNlQueryRequest(BaseModel):
    """自然语言表格查询请求体（Phase 1C + 1D）

    - session_id（Phase 1D）：会话标识，用于绑定「上一轮结构化查询上下文」。
      前端每次进入聊天页生成一个，清空对话时轮换；
      未提供时回落为 character_id（仍严格绑定 user_id）。
    """
    message: str
    character_id: Optional[str] = None   # 可选：用角色专属 model+api_key 做「意图解析」
    session_id: Optional[str] = None     # 可选：对话内连续分页的上下文归属


@router.post('/excel/nl-query')
async def excel_nl_query(
    req: ExcelNlQueryRequest,
    current_user: User = Depends(get_current_active_user)
):
    """自然语言 → Structured Query（Phase 1C / 1D / 2）

    LLM 只负责把自然语言翻译成查询参数草图（含筛选 operator），所有文件 / Sheet /
    列名都会拿真实 schema 校验；受控 SQL 由 Python 构造，实际数据行由 DuckDB
    （或 Python 参考引擎）从 representation 中精确读取。
    无法确定时返回 status='clarify'，绝不编造。
    本接口不接受任何 SQL 文本，也不接受 engine 参数（固定使用默认引擎）。
    """
    from backend.excel import nl_query as excel_nl
    from backend.services.llm_service import get_llm, LLMFactory, LLMConfig
    from backend.config.settings import settings

    message = (req.message or '').strip()
    if not message:
        raise HTTPException(status_code=400, detail='message 不能为空')

    try:
        # 可选：角色专属模型（与 /query、/speak/stream 保持一致的行为）
        llm = None
        # 后续 2A 验收：回传**服务端实际生效的模型名**（只回模型名，不含密钥），
        # 供"多模型混合稳定性"验收按样本记录 model，而不是让脚本自己猜。
        effective_model = settings.LLM_MODEL
        if req.character_id:
            from backend.services.character_service import character_service
            character = character_service.get_character(req.character_id, current_user.id)
            if character is None:
                raise HTTPException(status_code=404, detail='角色不存在')
            if character.model and character.api_key:
                llm = LLMFactory.create_llm(LLMConfig(
                    provider=settings.LLM_PROVIDER,
                    api_key=character.api_key,
                    base_url=settings.LLM_BASE_URL,
                    model=character.model,
                    embedding_model=settings.EMBEDDING_MODEL,
                    temperature=0.0,
                    max_tokens=settings.LLM_MAX_TOKENS,
                ))
                effective_model = character.model
        if llm is None:
            llm = get_llm()

        # 在 Provider await 之前捕获 Excel NL 请求的 admission generation。
        excel_character_id = None
        excel_pair_generation = None
        if req.character_id:
            try:
                excel_character_id = int(req.character_id)
            except (TypeError, ValueError):
                excel_character_id = None
            if excel_character_id is not None:
                excel_pair_generation = get_conversation_pair_generation(
                    current_user.id, excel_character_id)

        catalog = excel_store.list_excel_catalog(user_id=current_user.id)

        # Phase 1D / 3A：取出本会话的「上一轮查询上下文」与「上一轮统计上下文」
        # （两者分别存储、严格绑定 user_id + session_key，互不污染）
        from backend.excel.query_context import (
            get_context_store,
            get_aggregate_store,
            get_analysis_store,
            ExcelQueryContext,
            AggregateContext,
            AnalysisContext,
        )
        session_key = (req.session_id or '').strip() or (f'char:{req.character_id}' if req.character_id else 'default')
        store = get_context_store()
        agg_store = get_aggregate_store()
        analysis_store = get_analysis_store()
        prev_ctx = store.get_for_pagination(current_user.id, session_key)
        prev_agg_ctx = agg_store.get_for_inheritance(current_user.id, session_key)
        prev_analysis_ctx = analysis_store.get_for_inheritance(current_user.id, session_key)

        outcome = await excel_nl.run_nl_query(
            message,
            catalog,
            llm=llm,
            context=prev_ctx,
            aggregate_context=prev_agg_ctx,
            analysis_context=prev_analysis_ctx,
            user_id=current_user.id,
            session_key=session_key,
        )

        # 只有「成功的 Excel 结构化查询 / 统计」才成为可继续的上下文；
        # 其它情况（闲聊/澄清/失败）标记为非表格轮次，阻断错误的上下文复用。
        # 两类上下文互相隔离：统计成功会令分页上下文失效，反之亦然。
        status = outcome.get('status')
        excel_pair_lock = None
        excel_pair_acquired = False
        excel_conv_lock = None
        excel_conv_acquired = False
        conv_id = None

        try:
            if excel_pair_generation is not None:
                excel_pair_lock = get_conversation_pair_lock(
                    current_user.id, excel_character_id)
                await excel_pair_lock.acquire()
                excel_pair_acquired = True

                if excel_pair_generation != get_conversation_pair_generation(
                        current_user.id, excel_character_id):
                    return {
                        'success': False,
                        'status': 'error',
                        'stale': True,
                        'message': '对话已被清空，请重新发送',
                        'error_code': 'CONVERSATION_CLEARED',
                        'timestamp': datetime.now().isoformat(),
                    }

            if status == 'ok' and outcome.get('new_analysis_context'):
                # Phase 4A：多步分析成功 -> 只保留分析上下文（分页/统计上下文同时失效）
                try:
                    analysis_store.save_analysis(AnalysisContext(**outcome['new_analysis_context']))
                except Exception as ana_err:
                    logger.warning(f'保存多步分析上下文失败：{ana_err}')
                store.mark_other_turn(current_user.id, session_key)
                agg_store.mark_other_turn(current_user.id, session_key)
            elif status == 'ok' and outcome.get('new_aggregate_context'):
                try:
                    agg_store.save_aggregate(AggregateContext(**outcome['new_aggregate_context']))
                except Exception as agg_err:
                    logger.warning(f'保存统计上下文失败：{agg_err}')
                store.mark_other_turn(current_user.id, session_key)
                analysis_store.mark_other_turn(current_user.id, session_key)
            elif status == 'ok' and outcome.get('new_context'):
                try:
                    store.save_excel(ExcelQueryContext(**outcome['new_context']))
                except Exception as ctx_err:  # 上下文保存失败不应影响查询结果
                    logger.warning(f'保存表格查询上下文失败：{ctx_err}')
                agg_store.mark_other_turn(current_user.id, session_key)
                analysis_store.mark_other_turn(current_user.id, session_key)
            else:
                store.mark_other_turn(current_user.id, session_key)
                agg_store.mark_other_turn(current_user.id, session_key)
                analysis_store.mark_other_turn(current_user.id, session_key)

            # ===== 对话历史持久化（表格查询模式）=====
            # 只有 admission generation 仍有效的请求才允许解析/创建 Conversation。
            # character_id 缺失时保持原有“不持久化 Conversation”的兼容行为。
            if status != 'not_excel' and excel_pair_generation is not None:
                conv_id = _resolve_rag_conversation_id(req.character_id, current_user.id)

                if conv_id is not None:
                    excel_conv_lock = get_conversation_lock(conv_id)
                    await excel_conv_lock.acquire()
                    excel_conv_acquired = True

                    if not conversation_service.conversation_exists(
                            conv_id, current_user.id, excel_character_id):
                        return {
                            'success': False,
                            'status': 'error',
                            'stale': True,
                            'message': '对话已被清空，请重新发送',
                            'error_code': 'CONVERSATION_CLEARED',
                            'timestamp': datetime.now().isoformat(),
                        }

                    def _persist_excel_turn(role: str, content: str, snapshot: Any = None) -> None:
                        """端点内的薄封装：委托 ``persist_excel_turn``（生产唯一写入口）。"""
                        persist_excel_turn(conv_id, role, content, effective_model, snapshot)

                    _persist_excel_turn('user', message)
                    try:
                        _history_snapshot = build_excel_history_snapshot(outcome)
                    except Exception as se:            # 快照构建失败绝不影响查询响应
                        _history_snapshot = None
                        logger.warning('构建 Excel 历史快照失败（忽略）：%s', se)
                    _persist_excel_turn(
                        'assistant', outcome.get('message') or '（表格查询完成）',
                        _history_snapshot)
        finally:
            if excel_conv_acquired and excel_conv_lock is not None:
                try:
                    excel_conv_lock.release()
                except Exception:
                    pass
                finally:
                    excel_conv_acquired = False
            if excel_pair_acquired and excel_pair_lock is not None:
                try:
                    excel_pair_lock.release()
                except Exception:
                    pass
                finally:
                    excel_pair_acquired = False

        return {
            'success': True,
            'status': outcome.get('status'),
            'message': outcome.get('message'),
            # 后续 2A：provider/内部错误的稳定错误码（如 LLM_QUOTA_EXCEEDED），
            # 前端可据此做提示；**不含任何 provider 原始报文或密钥**。
            'error_code': outcome.get('error_code'),
            # 服务端实际生效的模型名（仅模型名，不含密钥/Base URL），
            # 用于"多模型混合稳定性"验收按样本记录 model。
            'llm_model': effective_model,
            'intent': outcome.get('intent'),
            'turn': outcome.get('turn'),
            'continued': outcome.get('continued', False),
            # 后续 2A：本轮是否走了「确定性分页快路径」（未调用 LLM）
            'fast_path': bool(outcome.get('fast_path')),
            'engine': outcome.get('engine'),
            'relaxed_filters': outcome.get('relaxed_filters', []),
            'inherited_from': outcome.get('inherited_from', ''),
            'aggregate': outcome.get('aggregate'),
            'group_aggregate': outcome.get('group_aggregate'),
            # Phase 4A：两步分析结果（含中间结果，便于追溯）
            'multi_step': outcome.get('multi_step'),
            'statistical_guard': bool(outcome.get('statistical_guard')),
            'analysis_guard': bool(outcome.get('analysis_guard')),
            # Phase 4B：LLM 过度规划成两步时，是否被降级为单步分组统计
            'analysis_downgraded': bool(outcome.get('analysis_downgraded')),
            # 后续 2A：单步分组统计被**确定性升级**为两步分析（未调用 LLM）
            'analysis_upgraded': bool(outcome.get('analysis_upgraded')),
            'pagination': outcome.get('pagination'),
            'document': outcome.get('document'),
            'sheet': outcome.get('sheet'),
            'query': outcome.get('query'),
            'result': outcome.get('result'),
            'candidates': outcome.get('candidates', []),
            'stage': outcome.get('stage'),
            'details': outcome.get('details'),
            'timestamp': datetime.now().isoformat(),
        }
    except HTTPException:
        raise
    except Exception as e:
        # 稳定性补丁：兜底也走统一分类（绝不把 provider 原始报文回给前端）
        classified = classify_llm_error(e)
        log_classified('nl_query_endpoint', classified)
        raise HTTPException(status_code=classified.http_status,
                            detail=classified.to_response())

