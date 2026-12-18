"""
对话历史持久化服务（第二十阶段）

存储结构（复用现有表，不新增表、不新增字段）：
- conversations: 一次对话容器，按 (user_id, character_id) 唯一关联一个“当前对话”
    - character_id: Integer（无 FK 约束，仅语义关联 ai_characters.id）
    - user_id:       Integer（无 FK 约束，仅语义关联 users.id）
    - texts:         JSON（NOT NULL，遗留冗余字段；本阶段不维护，置 []）
- texts:            单条消息
    - conversation_id: Integer（无 FK 约束，仅语义关联 conversations.id）
    - role:          'user' | 'assistant'
    - content:       完整文本
    - model / token_used / created_at: 可选
    - meta_info:     JSON（复用已有列，不新增字段）
                     本阶段约定写入 {'source': 'chat' | 'rag' | 'excel'}

设计要点：
- Character(普通 Chat) 的对话 = 每个 (用户, 角色) 一个当前 Conversation
- 用户消息在流式开始前写入；AI 回复在完整流式结束后写入一次（不按 chunk 写库）
- 多轮：每次发送先加载该 Conversation 的历史 Text，注入 LLM messages
- 消息来源隔离：三类能力统一打 source 标记（chat / rag / excel）。
  Excel 表格查询属独立工具能力，其整轮（user + assistant）不参与普通聊天上下文，
  由调用方通过 get_history(exclude_sources=[SOURCE_EXCEL]) 丢弃。
  历史遗留消息 meta_info 为空 → 视为「无来源标记」，永不被排除（向后兼容）。
"""
import asyncio
from typing import List, Dict, Optional, Sequence, Tuple

from backend.database.base import SessionLocal
from backend.models.character import Conversation, Text

# 单进程内按 Conversation 的异步锁（保留既有 main.conv_locks 名称/语义）。
# 说明边界：仅在单进程内有效；多 worker 部署仍需 DB/Redis 级互斥。
conv_locks: Dict[int, asyncio.Lock] = {}
# 按 (user_id, character_id) 的生命周期锁：覆盖“尚未创建 Conversation”的窗口，
# 并让普通 Chat 与 Clear 使用同一把锁，避免 Clear 在活动生成期间删除对话。
_conversation_pair_locks: Dict[Tuple[int, int], asyncio.Lock] = {}
# Clear 成功一次就递增；旧请求若在等待锁期间跨过 Clear，必须拒绝继续执行。
_conversation_pair_generations: Dict[Tuple[int, int], int] = {}


def get_conversation_lock(conversation_id: int) -> asyncio.Lock:
    lock = conv_locks.get(conversation_id)
    if lock is None:
        lock = asyncio.Lock()
        conv_locks[conversation_id] = lock
    return lock


def get_conversation_pair_lock(user_id: int, character_id: int) -> asyncio.Lock:
    key = (int(user_id), int(character_id))
    lock = _conversation_pair_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _conversation_pair_locks[key] = lock
    return lock


def get_conversation_pair_generation(user_id: int, character_id: int) -> int:
    return _conversation_pair_generations.get((int(user_id), int(character_id)), 0)


def bump_conversation_pair_generation(user_id: int, character_id: int) -> int:
    key = (int(user_id), int(character_id))
    generation = _conversation_pair_generations.get(key, 0) + 1
    _conversation_pair_generations[key] = generation
    return generation

# 消息来源标记：写入 texts.meta_info['source']，用于按能力隔离 LLM 上下文
SOURCE_CHAT = 'chat'      # 普通角色聊天
SOURCE_RAG = 'rag'        # 知识库检索问答

# 旧版本在 Provider 异常时写入的 assistant 占位文本（124dece / 17f8829）。
# 仅做精确文本过滤；不改数据库，不按“失败/重试”等宽泛关键词误伤正常回答。
LEGACY_FAILED_ASSISTANT_CONTENT = '（内容生成失败，请重试）'
SOURCE_EXCEL = 'excel'    # Excel 表格查询（独立工具能力）


class ConversationService:
    """对话历史服务（数据库持久化，conversations/texts 表）"""

    def get_or_create_conversation_id(self, user_id: int, character_id: int) -> int:
        """获取或创建 (user_id, character_id) 对应的当前对话，返回 conversation.id"""
        db = SessionLocal()
        try:
            conv = db.query(Conversation).filter(
                Conversation.user_id == user_id,
                Conversation.character_id == character_id,
            ).first()
            if conv is None:
                conv = Conversation(
                    user_id=user_id,
                    character_id=character_id,
                    title='',
                    texts=[],
                )
                db.add(conv)
                db.commit()
                db.refresh(conv)
            return conv.id
        finally:
            db.close()

    def get_existing_conversation_id(self, user_id: int, character_id: int) -> Optional[int]:
        """仅查询已存在的对话 id；不存在返回 None（用于读历史，不自动创建）"""
        db = SessionLocal()
        try:
            conv = db.query(Conversation).filter(
                Conversation.user_id == user_id,
                Conversation.character_id == character_id,
            ).first()
            return conv.id if conv else None
        finally:
            db.close()

    def get_conversation_ids_for_character(
            self, user_id: int, character_id: int) -> List[int]:
        """返回某 (user, character) 的全部 Conversation ID，按 ID 升序。"""
        db = SessionLocal()
        try:
            rows = db.query(Conversation.id).filter(
                Conversation.user_id == user_id,
                Conversation.character_id == character_id,
            ).order_by(Conversation.id.asc()).all()
            return [int(row[0]) for row in rows]
        finally:
            db.close()

    def conversation_exists(
            self, conversation_id: int, user_id: int, character_id: int) -> bool:
        """确认 Conversation 仍存在且仍属于当前 (user, character)。

        用于活动流在取得生命周期锁后，拒绝已 Clear 的旧 Conversation；
        不把旧请求自动迁移到 Clear 后新建的 Conversation。
        """
        db = SessionLocal()
        try:
            return db.query(Conversation.id).filter(
                Conversation.id == conversation_id,
                Conversation.user_id == user_id,
                Conversation.character_id == character_id,
            ).first() is not None
        finally:
            db.close()

    def get_history(
            self,
            conversation_id: int,
            exclude_sources: Optional[List[str]] = None,
            before_message_id: Optional[int] = None,
    ) -> List[Dict]:
        """按时间顺序返回对话消息。

        返回字段：id / conversation_id / role / content / created_at / meta_info。
        before_message_id 是排除边界（仅取 Text.id < 该消息的历史）；默认不截断。
        exclude_sources: 需要整体丢弃的消息来源列表（按 meta_info['source'] 判定）。
            用于隔离独立工具能力——例如普通聊天传入 [SOURCE_EXCEL]，则 Excel 表格
            查询的整轮（user + assistant）都不会进入 LLM 上下文。
            历史遗留消息 meta_info 为空 → 视为「无来源标记」，永不排除（向后兼容）。
        """
        db = SessionLocal()
        try:
            query = db.query(Text).filter(
                Text.conversation_id == conversation_id
            )
            if before_message_id is not None:
                query = query.filter(Text.id < before_message_id)
            texts = query.order_by(Text.id.asc()).all()
            excluded = set(exclude_sources or [])
            messages: List[Dict] = []
            for t in texts:
                meta = t.meta_info if isinstance(t.meta_info, dict) else None
                if excluded and (meta or {}).get('source') in excluded:
                    continue
                # 失败请求不进入历史/模型上下文；旧消息没有 status 时保持原行为。
                if (meta or {}).get('status') == 'failed':
                    continue
                # 兼容旧版本写入的 assistant 失败占位：精确文本过滤，保留数据库原记录。
                if (t.role == 'assistant'
                        and (t.content or '').strip() == LEGACY_FAILED_ASSISTANT_CONTENT):
                    continue
                messages.append({
                    'id': t.id,
                    'conversation_id': t.conversation_id,
                    'role': t.role,
                    'content': t.content,
                    'created_at': t.created_at.isoformat() if t.created_at else None,
                    'meta_info': meta,
                })
            return messages
        finally:
            db.close()

    def get_regenerate_target(
            self,
            user_id: int,
            character_id: int,
            target_user_message_id: int,
            target_assistant_message_id: int,
            expected_source: str,
    ) -> Optional[Dict]:
        """读取并验证 regenerate 目标对；任何归属/角色/来源/顺序异常均返回 None。"""
        db = SessionLocal()
        try:
            conversation = db.query(Conversation).filter(
                Conversation.user_id == user_id,
                Conversation.character_id == character_id,
            ).first()
            if conversation is None:
                return None

            user_message = db.query(Text).filter(
                Text.id == target_user_message_id,
                Text.conversation_id == conversation.id,
                Text.role == 'user',
            ).first()
            assistant_message = db.query(Text).filter(
                Text.id == target_assistant_message_id,
                Text.conversation_id == conversation.id,
                Text.role == 'assistant',
            ).first()
            if user_message is None or assistant_message is None:
                return None
            if user_message.id >= assistant_message.id:
                return None
            # 只允许相邻的目标对，禁止跨轮次猜测关联。
            between = db.query(Text.id).filter(
                Text.conversation_id == conversation.id,
                Text.id > user_message.id,
                Text.id < assistant_message.id,
            ).first()
            if between is not None:
                return None

            user_meta = user_message.meta_info if isinstance(user_message.meta_info, dict) else {}
            assistant_meta = assistant_message.meta_info if isinstance(assistant_message.meta_info, dict) else {}
            if user_meta.get('source') != expected_source:
                return None
            if assistant_meta.get('source') != expected_source:
                return None
            if not (user_message.content or '').strip() or not (assistant_message.content or '').strip():
                return None

            return {
                'conversation_id': conversation.id,
                'user_id': user_message.id,
                'user_content': user_message.content,
                'assistant_id': assistant_message.id,
                'assistant_content': assistant_message.content,
                'source': expected_source,
            }
        finally:
            db.close()

    def replace_assistant_message(
            self,
            user_id: int,
            character_id: int,
            conversation_id: int,
            target_user_message_id: int,
            target_assistant_message_id: int,
            expected_source: str,
            expected_old_content: str,
            new_content: str,
            model: Optional[str] = None,
    ) -> bool:
        """原子替换 assistant 正文；只允许操作请求已确定的 Conversation。"""
        if not new_content:
            return False
        db = SessionLocal()
        try:
            conversation = db.query(Conversation).filter(
                Conversation.id == conversation_id,
                Conversation.user_id == user_id,
                Conversation.character_id == character_id,
            ).first()
            if conversation is None:
                return False

            user_message = db.query(Text).filter(
                Text.id == target_user_message_id,
                Text.conversation_id == conversation.id,
                Text.role == 'user',
            ).first()
            assistant_message = db.query(Text).filter(
                Text.id == target_assistant_message_id,
                Text.conversation_id == conversation.id,
                Text.role == 'assistant',
            ).first()
            if user_message is None or assistant_message is None:
                return False
            if user_message.id >= assistant_message.id:
                return False
            between = db.query(Text.id).filter(
                Text.conversation_id == conversation.id,
                Text.id > user_message.id,
                Text.id < assistant_message.id,
            ).first()
            if between is not None:
                return False

            user_meta = user_message.meta_info if isinstance(user_message.meta_info, dict) else {}
            assistant_meta = assistant_message.meta_info if isinstance(assistant_message.meta_info, dict) else {}
            if user_meta.get('source') != expected_source:
                return False
            if assistant_meta.get('source') != expected_source:
                return False
            if assistant_message.content != expected_old_content:
                return False

            # 条件 UPDATE：只有旧正文未被并发请求改写时才成功。
            updated = db.query(Text).filter(
                Text.id == target_assistant_message_id,
                Text.conversation_id == conversation.id,
                Text.role == 'assistant',
                Text.content == expected_old_content,
            ).update({
                Text.content: new_content,
                Text.model: model,
            }, synchronize_session=False)
            if updated != 1:
                db.rollback()
                return False
            db.commit()
            return True
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def append_message(
            self,
            conversation_id: int,
            role: str,
            content: str,
            model: Optional[str] = None,
            meta_info: Optional[Dict] = None,
    ) -> Optional[int]:
        """写入一条消息，返回消息 id（供失败时精确标记当前消息）。

        meta_info: 消息元数据（本阶段为 {'source': ...}）。
            默认 None → 与旧行为完全一致（列写 NULL，不参与任何来源过滤）。
        """
        db = SessionLocal()
        try:
            text = Text(
                conversation_id=conversation_id,
                role=role,
                content=content,
                model=model,
                meta_info=meta_info,
            )
            db.add(text)
            db.commit()
            return text.id
        finally:
            db.close()

    def mark_message_failed(
            self,
            message_id: int,
            conversation_id: int,
            user_id: int,
    ) -> bool:
        """把当前请求的 user 消息标记为 failed；保留已有 meta_info 字段。

        只允许修改属于指定 conversation + user 的消息；找不到返回 False。
        """
        db = SessionLocal()
        try:
            conversation = db.query(Conversation).filter(
                Conversation.id == conversation_id,
                Conversation.user_id == user_id,
            ).first()
            if conversation is None:
                return False
            text = db.query(Text).filter(
                Text.id == message_id,
                Text.conversation_id == conversation_id,
            ).first()
            if text is None:
                return False
            meta = dict(text.meta_info) if isinstance(text.meta_info, dict) else {}
            meta['status'] = 'failed'
            text.meta_info = meta
            db.commit()
            return True
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()


    def clear_conversation(
            self, user_id: int, character_id: int,
            conversation_ids: Sequence[int]) -> bool:
        """删除调用方锁定并复核过的目标 Conversation 及其 Text。

        conversation_ids 是唯一删除边界；空集合为幂等 no-op，不执行 commit。
        """
        db = SessionLocal()
        try:
            target_ids = sorted({int(cid) for cid in conversation_ids})
            if not target_ids:
                return True

            convs = db.query(Conversation).filter(
                Conversation.id.in_(target_ids),
                Conversation.user_id == user_id,
                Conversation.character_id == character_id,
            ).all()
            if not convs:
                return True

            matched_ids = [int(conv.id) for conv in convs]
            db.query(Text).filter(Text.conversation_id.in_(matched_ids)).delete(
                synchronize_session=False)
            db.query(Conversation).filter(
                Conversation.id.in_(matched_ids),
                Conversation.user_id == user_id,
                Conversation.character_id == character_id,
            ).delete(synchronize_session=False)
            db.commit()
            return True
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()


# 创建全局实例
conversation_service = ConversationService()
