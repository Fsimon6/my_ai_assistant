# -*- coding: utf-8 -*-
"""
FastAPI主应用入口
"""
import sys
import os
import time
import json
import asyncio
import logging
import inspect
from collections import deque
from dataclasses import dataclass

from backend.services.conversation_service import (
    conv_locks, get_conversation_lock, get_conversation_pair_generation,
    get_conversation_pair_lock,
)
from datetime import datetime
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, HTTPException, UploadFile, File, Depends
from fastapi.responses import StreamingResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from typing import Optional, List
import uvicorn
from backend.middleware.auth import AuthMiddleware
from backend.middleware.logging import LoggingMiddleware
from backend.utils.logger import setup_logging
from backend.config.settings import settings
from backend.utils.auth import get_current_active_user
from backend.models.user import User
from backend.utils.exceptions import global_exception_handler

# 添加项目根目录到Python路径
current_dir = os.path.dirname(os.path.abspath(__file__))
project_root = os.path.dirname(current_dir)     # backend的父目录

# 配置日志
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
)
logger = logging.getLogger(__name__)


# ==================== R37 streaming response cleanup ownership ====================
# 仅用于本项目 Normal Chat / RAG 自己创建并独占传入的 async generator。
# 注意：aclose() 正常返回只表示 generator 关闭流程完成，不代表 generator
# finally 中的 conversation/pair lock release 一定成功；锁 release 的
# 可观测性问题仍按独立 remediation 处理。

_STREAM_DIAGNOSTICS_LIMIT = 32
_EMPTY_DIAGNOSTICS = ()
_STREAM_PRIORITY = {'P': 0, 'C': 1, 'G': 2, 'U': 3, 'E': 4}


@dataclass(frozen=True)
class _StreamWinner:
    exc: BaseException
    category: str
    source: str


@dataclass(frozen=True)
class _DiagnosticToken:
    category: str
    phase: str


class _CloseStateError(RuntimeError):
    """关闭状态机拒绝重复/并发 close 尝试。"""


class _RepeatedCallError(RuntimeError):
    """同一个 Response 实例不允许重复 __call__。"""


class _CleanupErrors(RuntimeError):
    """聚合无 primary 时的普通 cleanup Exception。"""

    def __init__(self, errors, diagnostics=_EMPTY_DIAGNOSTICS):
        self.errors = list(errors)
        self.diagnostics = (
            diagnostics if type(diagnostics) is tuple
            else _EMPTY_DIAGNOSTICS
        )
        if any(not isinstance(exc, Exception) for exc in self.errors):
            raise TypeError('_CleanupErrors accepts ordinary Exception only')
        super().__init__(
            'cleanup failed with %d error(s): %r'
            % (len(self.errors), self.errors)
        )


def _stream_exception_category(exc):
    if isinstance(exc, (KeyboardInterrupt, SystemExit)):
        return 'P'
    if isinstance(exc, asyncio.CancelledError):
        return 'C'
    if isinstance(exc, GeneratorExit):
        return 'G'
    if not isinstance(exc, Exception):
        return 'U'
    return 'E'


def _build_diagnostic_token(exc, phase):
    """只生成 category/phase token；不访问异常实例的 str/repr/traceback/type name。"""
    try:
        category = _stream_exception_category(exc)
        return _DiagnosticToken(category=category, phase=phase)
    except Exception:
        return None


def _build_cleanup_diagnostics(winner):
    """只返回 exact tuple；普通诊断失败回退共享空 tuple。"""
    try:
        token = _build_diagnostic_token(winner, 'cleanup-winner')
        if token is not None:
            return (token,)
    except Exception:
        pass
    return _EMPTY_DIAGNOSTICS


def _emit_diagnostic_token(token):
    """仅在事件循环 callback 中执行的 best-effort 诊断日志。"""
    try:
        logger.warning(
            'stream %s secondary exception category=%s',
            token.phase, token.category)
    except Exception:
        pass


def _schedule_diagnostic_token(token):
    """唯一的诊断日志调度入口；调度失败只视为诊断丢失。"""
    try:
        loop = asyncio.get_running_loop()
        loop.call_soon(_emit_diagnostic_token, token)
    except Exception:
        pass


def _schedule_secondary_diagnostic(exc, phase):
    """Construction failure 的 secondary diagnostic 统一入口。"""
    try:
        token = _build_diagnostic_token(exc, phase)
        if token is not None:
            _schedule_diagnostic_token(token)
    except Exception:
        pass


def _select_stream_winner(primary, cleanup):
    """返回 _StreamWinner；source = PRIMARY / CLEANUP。"""
    if primary is None and cleanup is None:
        return None
    if primary is None:
        return _StreamWinner(
            cleanup, _stream_exception_category(cleanup), 'CLEANUP')
    if cleanup is None:
        return _StreamWinner(
            primary, _stream_exception_category(primary), 'PRIMARY')

    primary_category = _stream_exception_category(primary)
    cleanup_category = _stream_exception_category(cleanup)
    if _STREAM_PRIORITY[cleanup_category] < _STREAM_PRIORITY[primary_category]:
        return _StreamWinner(cleanup, cleanup_category, 'CLEANUP')
    # 同类别或 primary 优先级更高：primary-first
    return _StreamWinner(primary, primary_category, 'PRIMARY')


class _OwnedStreamingResponse(StreamingResponse):
    """项目专用：明确拥有并关闭 route 自己创建的 async generator。"""

    def __init__(self, content, **kwargs):
        if not inspect.isasyncgen(content):
            raise TypeError(
                '_OwnedStreamingResponse requires an async generator '
                'created and exclusively owned by the route')
        super().__init__(content, **kwargs)
        self._owned_iterator = content
        self._call_started = False
        self._close_state = 'NOT_ATTEMPTED'
        # 诊断属于本响应实例；绝不能用模块级共享容器，否则并发/相邻请求
        # 的 cleanup 诊断会互相污染，也无法区分请求归属。
        self._diagnostics = deque(maxlen=_STREAM_DIAGNOSTICS_LIMIT)
        self._diagnostics_dropped = 0

    def _record(self, exc):
        """整个诊断操作普通 Exception 隔离；不捕获 BaseException。"""
        try:
            token = _build_diagnostic_token(exc, 'cleanup-secondary')
            if token is not None:
                try:
                    if len(self._diagnostics) >= self._diagnostics.maxlen:
                        self._diagnostics_dropped += 1
                    self._diagnostics.append(token)
                except Exception:
                    pass
                _schedule_diagnostic_token(token)
        except Exception:
            pass

    async def _close_owned_iterator(self):
        if self._close_state == 'SUCCEEDED':
            return
        if self._close_state == 'ATTEMPTING':
            raise _CloseStateError('concurrent close attempt')
        if self._close_state != 'NOT_ATTEMPTED':
            raise _CloseStateError(
                'close not completed: %s' % self._close_state)

        self._close_state = 'ATTEMPTING'
        try:
            await self._owned_iterator.aclose()
        except asyncio.CancelledError:
            self._close_state = 'INTERRUPTED_CANCELLED'
            raise
        except GeneratorExit:
            self._close_state = 'INTERRUPTED_GENERATOR_EXIT'
            raise
        except (KeyboardInterrupt, SystemExit):
            self._close_state = 'INTERRUPTED_PROCESS_LEVEL'
            raise
        except Exception:
            self._close_state = 'FAILED_ORDINARY'
            raise
        except BaseException:
            self._close_state = 'INTERRUPTED_UNCLASSIFIED_BASEEXCEPTION'
            raise
        else:
            self._close_state = 'SUCCEEDED'

    async def __call__(self, scope, receive, send):
        if self._call_started:
            raise _RepeatedCallError('response instance already called')
        self._call_started = True

        primary = None
        try:
            await super().__call__(scope, receive, send)
        except BaseException as exc:
            primary = exc
        finally:
            # primary process-level：不启动新的异步 cleanup，立即传播。
            if primary is not None and isinstance(
                    primary, (KeyboardInterrupt, SystemExit)):
                self._close_state = 'SKIPPED_PROCESS_LEVEL'
                raise primary

            cleanup_exc = None
            try:
                await self._close_owned_iterator()
            except BaseException as exc:
                cleanup_exc = exc

            selection = _select_stream_winner(primary, cleanup_exc)
            if selection is None:
                return

            winner = selection.exc
            category = selection.category
            source = selection.source
            if source == 'PRIMARY':
                if cleanup_exc is not None:
                    self._record(cleanup_exc)
                raise winner

            # cleanup 获胜
            if primary is None and category == 'E':
                diagnostics = _build_cleanup_diagnostics(winner)
                raise _CleanupErrors(
                    [winner], diagnostics=diagnostics) from winner
            if primary is not None:
                self._record(primary)
            raise winner


async def _construct_owned_streaming_response(generator, **kwargs):
    """构造 Response；构造失败时按 R43 设计处理 generator cleanup。"""
    try:
        return _OwnedStreamingResponse(generator, **kwargs)
    except BaseException as construction_exc:
        # process-level construction error：不启动新的异步 cleanup。
        if isinstance(construction_exc, (KeyboardInterrupt, SystemExit)):
            raise

        cleanup_exc = None
        try:
            await generator.aclose()
        except BaseException as exc:
            cleanup_exc = exc

        selection = _select_stream_winner(construction_exc, cleanup_exc)
        if selection is not None and selection.source == 'CLEANUP':
            _schedule_secondary_diagnostic(
                construction_exc, 'construction-suppressed')
            raise selection.exc

        if cleanup_exc is not None:
            _schedule_secondary_diagnostic(cleanup_exc, 'construction-cleanup')
        raise construction_exc


# 导入配置
try:
    # EFFECTIVE_ENV 与 Config 出自**同一个**解析结果（backend/config/__init__.py），
    # 启动日志与配置类选择不会出现两种口径。
    from backend.config import Config, env as EFFECTIVE_ENV
    print('√ 配置加载成功')
except Exception as e:
    print(f'× 配置加载失败：{e}')
    EFFECTIVE_ENV = 'development'
    # 创建默认配置
    class Config:
        PROJECT_NAME = '我的AI知识库助手'
        APP_VERSION = '1.0.0'
        APP_DESCRIPTION = '基于大模型的本地知识库智能问答助手'
        HOST = '0.0.0.0'
        PORT = 8000
        DEBUG = True
        BACKEND_CORS_ORIGINS = ['http://localhost:5173', 'http://127.0.0.1:5173']
        API_V1_PREFIX = '/api/v1'
        APP_NAME = 'My AI Assistant'
        DATABASE_URL = 'sqlite:///./data/ai_assistant.db'
        WINDOWS_WEMP_DIR = os.getenv('TEMP', '/tmp')

def log_startup_configuration() -> None:
    """启动时打印生效配置（**绝不打印密钥内容**）。

    背景：`.env` 由 pydantic-settings 在**进程启动时读取一次**，运行期间使用内存配置；
    改 `.env` 后必须重启后端才会生效。这里把生效值打印出来，避免用户误以为热更新。
    """
    try:
        from backend.config.settings import settings
    except Exception as e:  # pragma: no cover - 配置不可用时不影响启动
        logger.warning('无法读取配置用于启动日志：%s', e)
        return

    def _base_host(url: str) -> str:
        try:
            from urllib.parse import urlparse
            return urlparse(url or '').netloc or '(未设置)'
        except Exception:
            return '(解析失败)'

    key_state = 'true' if (settings.API_KEY or '').strip() else 'false'
    logger.info(
        'configuration loaded at startup（改 .env 需重启进程才生效）\n'
        '  environment        = %s (config class = %s)\n'
        '  llm.provider       = %s\n'
        '  llm.model          = %s\n'
        '  llm.base_host      = %s\n'
        '  llm.temperature    = %s\n'
        '  embedding.model    = %s\n'
        '  api_key_configured = %s\n'
        '  cors_origins       = %s\n'
        '  vector_db_path     = %s',
        EFFECTIVE_ENV,
        Config.__name__,
        settings.LLM_PROVIDER,
        settings.LLM_MODEL,
        _base_host(settings.LLM_BASE_URL),
        settings.LLM_TEMPERATURE,
        settings.EMBEDDING_MODEL,
        key_state,
        ','.join(settings.BACKEND_CORS_ORIGINS or []) if isinstance(
            settings.BACKEND_CORS_ORIGINS, (list, tuple)) else settings.BACKEND_CORS_ORIGINS,
        settings.VECTOR_DB_PATH,
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用生命周期管理"""
    # 启动时
    logger.info(' AI助手启动中...')
    # 配置校验失败必须冒泡，禁止静默吞掉（JWT_SECRET 等必填项缺失即启动失败）
    Config.validate_config()
    # 生效配置可见性（不打印任何密钥内容）
    log_startup_configuration()

    # 创建必要目录（F1：向量库目录取自统一配置，不再硬编码）。
    # 上传临时目录优先使用 settings.UPLOAD_TEMP_DIR（testing 必须隔离）；
    # 留空时保持原有 ./data/uploads 行为。
    os.makedirs(settings.VECTOR_DB_PATH or './data/chroma_db', exist_ok=True)
    upload_temp_dir = (settings.UPLOAD_TEMP_DIR or '').strip()
    os.makedirs(upload_temp_dir or './data/uploads', exist_ok=True)

    # 启动时创建数据库表（init_db 内部会导入所有模型，确保 Base.metadata 已注册）
    from backend.database.base import init_db
    try:
        init_db()
    except Exception as e:
        logger.error(f' 数据库表初始化失败：{e}')
        raise

    logger.info(' 初始化完成')

    yield

    # 关闭时
    logger.info(' AI助手后端关闭')

# 初始化日志
setup_logging()
app = FastAPI(
    title=Config.APP_NAME,
    version=Config.APP_VERSION,
    description=Config.APP_DESCRIPTION,
    lifespan=lifespan,
    docs_url='/docs',
    redoc_url='/redoc',
    contact={
        'name': ':范西蒙',
        'email': '2376709678@qq.com',
    },
    license_info={
        'name': 'MIT',
        'url': 'https://opensource.org/licenses/MIT',
    }
)

# 注册全局异常处理器（仅兜底未显式处理的异常 → 统一信封，不影响 401/403/404/422）
app.add_exception_handler(Exception, global_exception_handler)

# 认证 / 日志中间件必须在应用启动前（构建期）注册，禁止在请求处理中重复 add_middleware
app.add_middleware(
    AuthMiddleware,
    public_paths=[
        "/docs", "/redoc", "/openapi.json", "/health",
        "/api/v1/auth/login", "/api/v1/auth/register"
    ]
)
app.add_middleware(LoggingMiddleware)


# 设置CORS（跨域资源共享）——必须注册在最外层（最后 add_middleware），
# 否则鉴权中间件返回的 401/403 等错误响应会缺少 Access-Control-Allow-Origin 头，
# 浏览器会把它当成 CORS 错误而非正常 401，导致前端无法触发“登录过期→跳登录”逻辑。
cors_origins = settings.BACKEND_CORS_ORIGINS
if isinstance(cors_origins, str):
    cors_origins = [o.strip() for o in cors_origins.split(',') if o.strip()]
if cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[str(origin) for origin in cors_origins],
        allow_credentials=True,
        allow_methods=['*'],
        allow_headers=['*'],
    )
else:
    # 未配置时的默认 CORS（仅在显式无配置时生效）
    app.add_middleware(
        CORSMiddleware,
        allow_origins=['http://localhost:5173', 'http://127.0.0.1:5173'],
        allow_credentials=True,
        allow_methods=['*'],
        allow_headers=['*'],
    )


# 添加请求日志中间件
@app.middleware('http')
async def log_request(request: Request, call_next):
    """请求日志中间件"""
    start_time = time.time()

    # 记录请求信息
    logger.info(f'{request.method} {request.url.path}')
    response = await call_next(request)

    # 计算处理时间
    process_time = time.time() - start_time
    response.headers['X-Process-Time'] = str(process_time)

    # 记录响应信息
    logger.info(f'    {response.status_code} ({process_time:.3f}s)')

    return response

# Pydantic模型
class SpeakRequest(BaseModel):
    message: str
    stream: Optional[bool] = False
    # S17-C：仅 regenerate 时提供；两者必须同时出现，后端会做归属/角色/来源校验。
    target_user_message_id: Optional[int] = None
    target_assistant_message_id: Optional[int] = None

# ======== Characters API 路由 ========
@app.post("/api/v1/characters/{character_id}/speak/stream")
async def speak_to_character_stream(
        character_id: str,
        request: SpeakRequest,
        current_user: User = Depends(get_current_active_user),
):
    """流式对话接口（真实 LLM：DashScope，复用已验证的 llm_service）

    第二十阶段：对话历史持久化
    - 用户消息在流式开始前写入 conversations/texts
    - 加载该 (用户, 角色) 的当前对话历史注入 LLM（多轮上下文）
    - AI 回复在完整流式结束后写入一次（不按 chunk 写库）
    """

    # 延迟导入，避免循环依赖（与 main.py 中其它 service 调用风格一致）
    from backend.services.llm_service import get_llm, LLMFactory, LLMConfig
    from backend.services.character_service import character_service
    from backend.services.conversation_service import (
        conversation_service, SOURCE_CHAT, SOURCE_EXCEL, SOURCE_RAG,
    )

    # 归属查询（防 IDOR）：角色不存在 / 不属于当前用户（含已删除）→ 404
    character = character_service.get_character(character_id, user_id=current_user.id)
    if character is None:
        raise HTTPException(status_code=404, detail='角色不存在或已被删除')

    # 必须在 endpoint handler admission 阶段捕获；不能延迟到惰性 async generator 内部。
    admitted_pair_generation = get_conversation_pair_generation(
        current_user.id, character.id)

    async def generate():
        full_response = ''
        lock = None
        lock_acquired = False
        pair_lock = None
        pair_lock_acquired = False
        pair_generation = admitted_pair_generation
        conv_id = None
        user_message_id = None
        assistant_saved = False
        regenerate_target = None
        effective_model = settings.LLM_MODEL  # 默认全局模型；保证异常分支始终有定义，避免 UnboundLocalError

        def _mark_failed() -> None:
            if conv_id is None or user_message_id is None or assistant_saved:
                return
            try:
                conversation_service.mark_message_failed(
                    user_message_id, conv_id, current_user.id)
            except Exception as me:
                logger.warning('标记聊天失败消息异常（忽略）：%s', me)

        try:
            # 角色设定（已在接口层做归属查询与 404，此处直接使用）
            system_prompt = character.system_prompt
            character_name = character.name
            character_model = character.model
            character_api_key = character.api_key

            # 解析并定位当前对话（与加锁在同一作用域内，保证并发串行化）
            conv_id = None
            cid_int = None
            try:
                cid_int = int(character_id)
            except (TypeError, ValueError):
                cid_int = None

            # 角色级 model + api_key 覆盖：两者都填写才使用角色专属配置，否则使用全局默认。
            # 必须在用户消息落库前确定 effective_model，避免 UnboundLocalError。
            if character_model and character_api_key:
                effective_model = character_model
                llm = LLMFactory.create_llm(LLMConfig(
                    provider=settings.LLM_PROVIDER,
                    api_key=character_api_key,
                    base_url=settings.LLM_BASE_URL,
                    model=character_model,
                    embedding_model=settings.EMBEDDING_MODEL,
                    temperature=settings.LLM_TEMPERATURE,
                    max_tokens=settings.LLM_MAX_TOKENS,
                ))
            else:
                effective_model = settings.LLM_MODEL
                llm = get_llm()
            logger.info(f'普通 Chat 使用模型：{effective_model}（角色级={bool(character_model and character_api_key)}）')

            target_user_id = request.target_user_message_id
            target_assistant_id = request.target_assistant_message_id
            has_target_user = target_user_id is not None
            has_target_assistant = target_assistant_id is not None
            if has_target_user != has_target_assistant:
                yield json.dumps({
                    'type': 'error',
                    'error': 'regenerate 目标消息参数不完整',
                    'timestamp': datetime.now().isoformat(),
                }) + '\n'
                return

            if has_target_user:
                if cid_int is None:
                    yield json.dumps({
                        'type': 'error',
                        'error': 'regenerate 目标角色无效',
                        'timestamp': datetime.now().isoformat(),
                    }) + '\n'
                    return
                regenerate_target = conversation_service.get_regenerate_target(
                    current_user.id, cid_int, target_user_id, target_assistant_id,
                    SOURCE_CHAT,
                )
                if regenerate_target is None or regenerate_target['user_content'] != request.message:
                    yield json.dumps({
                        'type': 'error',
                        'error': 'regenerate 目标消息无效或不属于当前会话',
                        'timestamp': datetime.now().isoformat(),
                    }) + '\n'
                    return
                conv_id = regenerate_target['conversation_id']

            if character is not None and cid_int is not None:
                # 生命周期锁覆盖“Conversation 创建前”的窗口；Clear 必须获取同一把锁。
                # pair_generation 已在 endpoint admission 捕获，此处不得重新捕获。
                pair_lock = get_conversation_pair_lock(current_user.id, character.id)
                await pair_lock.acquire()
                pair_lock_acquired = True

                # 等待锁期间如果发生 Clear，旧请求不得创建/写入新 Conversation。
                if pair_generation != get_conversation_pair_generation(
                        current_user.id, character.id):
                    yield json.dumps({
                        'type': 'error',
                        'error': '对话已被清空，请重新发送',
                        'timestamp': datetime.now().isoformat(),
                    }) + '\n'
                    return

                if conv_id is None:
                    conv_id = conversation_service.get_or_create_conversation_id(
                        current_user.id, cid_int
                    )
                # 同一对话的并发流式串行化：避免 user/assistant 历史交错或上下文串线
                lock = get_conversation_lock(conv_id)
                await lock.acquire()
                lock_acquired = True

                # Clear 与本流使用同一 pair lock；若旧流在等待期间被 Clear 删除，
                # 不得继续写入旧 Conversation，也不得自动迁移到 Clear 后的新 Conversation。
                if not conversation_service.conversation_exists(
                        conv_id, current_user.id, cid_int):
                    yield json.dumps({
                        'type': 'error',
                        'error': '对话已被清空，请重新发送',
                        'timestamp': datetime.now().isoformat(),
                    }) + '\n'
                    return

                if regenerate_target is not None:
                    # regenerate：原 user 已存在，上下文截止到目标 user 之前。
                    history = conversation_service.get_history(
                        conv_id,
                        exclude_sources=[SOURCE_EXCEL, SOURCE_RAG],
                        before_message_id=regenerate_target['user_id'],
                    )
                else:
                    # 首次/普通新一轮：先落库用户消息，再加载包含它的历史。
                    user_message_id = conversation_service.append_message(
                        conv_id, 'user', request.message, effective_model,
                        meta_info={'source': SOURCE_CHAT},
                    )
                    if user_message_id is None:
                        yield json.dumps({
                            'type': 'error',
                            'error': '保存用户消息失败',
                            'timestamp': datetime.now().isoformat(),
                        }) + '\n'
                        return
                    # 来源隔离（P-2）：Excel 表格查询（工具产物）与知识库问答（RAG）都属
                    # **独立能力**，其整轮（user + assistant）一律不进入普通聊天上下文。
                    history = conversation_service.get_history(
                        conv_id, exclude_sources=[SOURCE_EXCEL, SOURCE_RAG],
                    )
            else:
                history = []

            if regenerate_target is not None:
                messages = (
                    [{"role": "system", "content": system_prompt}]
                    + history
                    + [{"role": "user", "content": regenerate_target['user_content']}]
                )
            else:
                messages = [{"role": "system", "content": system_prompt}] + history

            llm_stream = llm.chat_completion(messages=messages, stream=True)
            llm_stream_error = None
            try:
                async for chunk in llm_stream:
                    full_response += chunk
                    yield json.dumps({
                        "type": "chunk",
                        "content": chunk,
                        "timestamp": datetime.now().isoformat(),
                    }) + "\n"
            except BaseException as stream_exc:
                llm_stream_error = stream_exc
                raise
            finally:
                try:
                    await llm_stream.aclose()
                except Exception as close_exc:
                    if llm_stream_error is None:
                        raise
                    logger.warning(
                        '关闭 Normal Chat LLM 流失败（保留原始异常）：%s: %s',
                        type(close_exc).__name__, close_exc)

            # AI 回复在完整流式结束后写入一次（不按 chunk 写库）
            if regenerate_target is not None:
                if not full_response:
                    yield json.dumps({
                        'type': 'error',
                        'error': '重新生成结果为空',
                        'timestamp': datetime.now().isoformat(),
                    }) + '\n'
                    return
                replaced = conversation_service.replace_assistant_message(
                    current_user.id,
                    cid_int,
                    conv_id,
                    regenerate_target['user_id'],
                    regenerate_target['assistant_id'],
                    SOURCE_CHAT,
                    regenerate_target['assistant_content'],
                    full_response,
                    effective_model,
                )
                if not replaced:
                    yield json.dumps({
                        'type': 'error',
                        'error': '更新原助手消息失败或目标已变更',
                        'timestamp': datetime.now().isoformat(),
                    }) + '\n'
                    return
                assistant_saved = True
            elif conv_id is not None and full_response:
                assistant_message_id = conversation_service.append_message(
                    conv_id, 'assistant', full_response, effective_model,
                    meta_info={'source': SOURCE_CHAT},
                )
                if assistant_message_id is None:
                    _mark_failed()
                    yield json.dumps({
                        'type': 'error',
                        'error': '保存助手消息失败',
                        'timestamp': datetime.now().isoformat(),
                    }) + '\n'
                    return
                assistant_saved = True

            yield json.dumps({
                "type": "complete",
                "content": full_response,
                "character_name": character_name,
                "timestamp": datetime.now().isoformat(),
            }) + "\n"
        except Exception as e:
            logger.error(f"流式对话LLM调用失败：{e}")
            # 失败请求不写 assistant 占位；只标记当前 user 消息，避免污染后续上下文。
            _mark_failed()
            yield json.dumps({
                "type": "error",
                "error": str(e),
                "timestamp": datetime.now().isoformat(),
            }) + "\n"
        except (asyncio.CancelledError, GeneratorExit):
            # 客户端断开/取消/生成器关闭：标记失败后原样抛出；不吞取消信号，
            # 也不把 KeyboardInterrupt/SystemExit 当作普通请求失败。
            _mark_failed()
            raise
        finally:
            if lock_acquired and lock is not None:
                try:
                    lock.release()
                except Exception:
                    pass
                finally:
                    lock_acquired = False
            if pair_lock_acquired and pair_lock is not None:
                try:
                    pair_lock.release()
                except Exception:
                    pass
                finally:
                    pair_lock_acquired = False

    stream_generator = generate()
    return await _construct_owned_streaming_response(
        stream_generator,
        media_type='application/x-ndjson',
        headers={
            'Cache-Control': 'no-cache',
            'Connection': 'keep-alive',
            'X-Accel-Buffering': 'no'
        }
    )

# 说明（R-1/R-2 修复）：此处原有一个**假实现**的非流式 /speak 端点
# （固定返回 "这是角色{id}的回复：{msg}"）。由于 app 级路由先于 include_router 注册，
# 它**遮蔽**了 backend/api/v1/characters.py 中真正带鉴权/归属校验的实现，
# 使后者永远不可达。该假桩已删除，非流式 /speak 恢复为 characters 路由实现。
# 注意：该端点当前仍为 legacy 规则型实现（非 LLM），且前端聊天固定走
# /speak/stream（Chat.vue 中 useStream = true），不依赖此端点。

# ======== 基础API路由 ========
# 导入API路由（统一使用 backend 包结构，避免运行目录/扁平导入问题）
from backend.api.v1 import api_router
from backend.api.v1.rag import router as rag_router

# api_router 内部子路由（auth/characters）均以各自模块前缀挂到 /api/v1 下
app.include_router(api_router, prefix=Config.API_V1_PREFIX)
# rag_router 自身已带 /api/v1/rag 前缀，直接挂载避免重复前缀
app.include_router(rag_router)
print('API router loaded')


# 根路径
@app.get('/')
async def root():
    """API根路径，返回基本信息"""
    system_info = {
        'platform': sys.platform,
        'python_version': sys.version,
        'host': Config.HOST,
        'port': Config.PORT,
        'vector_db_path': './data/chroma_db'
    }

    return {
        'success': True,
        'data': {
            'app': Config.APP_NAME,
            'versions': Config.APP_VERSION,
            'description': Config.APP_DESCRIPTION,
            'system': system_info,
            'docs': '/docs',
            'redoc': '/redoc',
            'database': 'SQLite',
            'vector_db': 'ChromaDB',
            'rag_system': '已集成'
        },
        'message': '欢迎使用My AI Assistant API'
    }

# 健康检查端点
@app.get('/health')
async def health_check():
    """健康检查端点"""
    return {
        'status': 'healthy',
        'platform': sys.platform,
        'environment': EFFECTIVE_ENV,
        'service': Config.APP_NAME,
        'versions': Config.APP_VERSION,
        'timestamp': datetime.now().isoformat(),
        'rag_system': 'active'
    }

# Windows信息端点
@app.get('/windows-info')
async def windows_info():
    """Windows系统信息（仅Windows可用）"""
    if sys.platform == 'win32':
        raise HTTPException(status_code=400, detail='此端点仅适用于Windows系统')

    import platform
    return {
        'system': platform.system(),
        'release': platform.release(),
        'versions': platform.version(),
        'machine': platform.machine(),
        'processor': platform.processor(),
    }

# 在 main.py 中添加测试路由（在合适的位置）
@app.get("/test-characters")
async def test_characters():
    return {"message": "测试路由正常工作"}

@app.get("/api/v1/test-characters")
async def test_v1_characters():
    return {"message": "API v1 测试路由正常工作"}

@app.get("/api/v1/test-rag")
async def test_rag():
    return {'message': 'RAG系统API测试路由正常工作'}


if __name__ == '__main__':
    print(f"\n🚀 启动我的AI知识库助手服务...")
    print(f"📌 后端地址: http://{Config.HOST}:{Config.PORT}")
    print(f"📚 API文档: http://{Config.HOST}:{Config.PORT}/docs")
    print(f'   RAG系统： 已集成')
    print(f'   向量数据库： 。/data/chroma_db')
    print("🛑 按 Ctrl+C 停止服务\n")

    uvicorn.run(
        app,
        host=Config.HOST,
        port=Config.PORT,
        reload=getattr(Config, 'DEBUG', True),
    )


