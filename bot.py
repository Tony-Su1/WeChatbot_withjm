# -*- coding: utf-8 -*-

# ***********************************************************************
# Modified based on KouriChat/KouriChat
# Copyright of this modification: Copyright (C) 2026, Tony-Su1
# Original project license and restrictions follow KouriChat/KouriChat.
# See LICENSE for the project notice and attribution.
# ***********************************************************************

import sys
import base64
import requests
import logging
import mimetypes
import tempfile
from datetime import datetime
import datetime as dt
import threading
import time
from openai import OpenAI
import random
from typing import Optional
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import shutil
import re
import ast
import knowledge_base as kb
import notification_gateway as notification_db
from jm_download_service import JmDownloadError, cleanup_task_dir, download_album_as_pdf, fetch_ranking_recommendations, fetch_tag_recommendations, fetch_title_search_results
from filelock import FileLock
from config import *
# ----------------------------------------------------------------------
# Compatibility helpers for OpenAI model parameter changes
# - GPT-5 series chat models do NOT accept `max_tokens`; use `max_completion_tokens` instead.
# - Older chat models continue to accept `max_tokens`.
# This wrapper keeps the rest of the codebase unchanged.
# ----------------------------------------------------------------------
def _model_uses_max_completion_tokens(model_name: str) -> bool:
    try:
        name = str(model_name or "").strip()
    except Exception:
        name = ""
    # GPT-5 family (gpt-5, gpt-5.1, gpt-5.1-instant, gpt-5.2, etc.)
    return name.startswith("gpt-5")

_temperature_capability_lock = threading.Lock()
_temperature_unsupported_models = set()


def _normalize_api_model_name(model_name: str) -> str:
    return str(model_name or "").strip().lower()


def _model_requires_default_temperature(model_name: str) -> bool:
    name = _normalize_api_model_name(model_name)
    if name.startswith("gpt-5"):
        return True
    with _temperature_capability_lock:
        return name in _temperature_unsupported_models


def _is_unsupported_temperature_error(error) -> bool:
    error_text = str(error or "").lower()
    if "temperature" not in error_text:
        return False
    return any(marker in error_text for marker in (
        "unsupported value",
        "unsupported parameter",
        "does not support",
        "not supported",
        "only the default",
    ))


def _mark_temperature_unsupported(model_name: str) -> None:
    name = _normalize_api_model_name(model_name)
    if not name:
        return
    with _temperature_capability_lock:
        _temperature_unsupported_models.add(name)


def _chat_completions_create(client_obj, *, model: str, messages, temperature=None, max_tokens: int = None,
                            stream: bool = False, **kwargs):
    params = {
        "model": model,
        "messages": messages,
        "stream": stream,
        **kwargs
    }
    if temperature is not None and not _model_requires_default_temperature(model):
        params["temperature"] = temperature
    if max_tokens is not None:
        if _model_uses_max_completion_tokens(model):
            params["max_completion_tokens"] = max_tokens
        else:
            params["max_tokens"] = max_tokens
    try:
        return client_obj.chat.completions.create(**params)
    except Exception as exc:
        if "temperature" not in params or not _is_unsupported_temperature_error(exc):
            raise
        _mark_temperature_unsupported(model)
        params.pop("temperature", None)
        logger.warning("模型 %s 不支持自定义 temperature，已改用服务端默认值并重试。", model)
        return client_obj.chat.completions.create(**params)

import queue
import json
import sqlite3
from threading import Timer
from bs4 import BeautifulSoup
from urllib.parse import urlparse
import os
import ctypes
os.environ["PROJECT_NAME"] = 'Tony-Su1/WeChatbot_withjm'
try:
    from wechat_control import NativeWeChat as WeChat
except ImportError as exc:
    print("[ERROR] The repository-owned WeChat control layer failed to import.")
    print(f"[ERROR] {exc}")
    raise SystemExit(1) from exc

def _listen_user_enabled(nickname, enabled_map=None):
    if enabled_map is None:
        enabled_map = globals().get('LISTEN_ENABLED_USERS', {})
    if not isinstance(enabled_map, dict):
        return True
    return bool(enabled_map.get(str(nickname), True))

# 生成用户昵称列表和prompt映射字典
user_names = [entry[0] for entry in LISTEN_LIST if _listen_user_enabled(entry[0])]
prompt_mapping = {entry[0]: entry[1] for entry in LISTEN_LIST}

# 编码检测和处理辅助函数
def safe_read_file_with_encoding(file_path, fallback_content=""):
    """
    安全地读取文件，自动处理编码问题。
    
    Args:
        file_path (str): 文件路径
        fallback_content (str): 如果所有编码都失败时返回的内容
        
    Returns:
        str: 文件内容
    """
    encodings_to_try = ['utf-8', 'gbk', 'gb2312', 'latin-1', 'cp1252']
    
    for encoding in encodings_to_try:
        try:
            with open(file_path, 'r', encoding=encoding) as f:
                content = f.read()
            
            # 如果不是UTF-8编码读取成功，自动转换为UTF-8
            if encoding != 'utf-8':
                logger.info(f"文件 {file_path} 使用 {encoding} 编码读取成功，正在转换为UTF-8")
                backup_path = f"{file_path}.bak_{int(time.time())}"
                try:
                    shutil.copy(file_path, backup_path)
                    with open(file_path, 'w', encoding='utf-8') as f:
                        f.write(content)
                    logger.info(f"已将文件转换为UTF-8编码: {file_path} (备份: {backup_path})")
                except Exception as save_err:
                    logger.error(f"转换文件编码失败: {save_err}")
            
            return content
            
        except UnicodeDecodeError:
            continue
        except Exception as e:
            logger.error(f"读取文件时发生错误: {file_path}, 编码: {encoding}, 错误: {e}")
            continue
    
    # 所有编码都失败，创建备份并返回备用内容
    logger.error(f"所有编码格式都无法读取文件: {file_path}")
    backup_path = f"{file_path}.corrupted_{int(time.time())}"
    try:
        shutil.copy(file_path, backup_path)
        logger.error(f"已备份损坏文件到: {backup_path}")
    except Exception as backup_err:
        logger.error(f"备份损坏文件失败: {backup_err}")
    
    return fallback_content

def safe_write_file_with_encoding(file_path, content, mode='w'):
    """
    安全地写入文件，自动处理编码问题。
    
    Args:
        file_path (str): 文件路径
        content (str): 要写入的内容
        mode (str): 写入模式，'w' 或 'a'
    """
    try:
        with open(file_path, mode, encoding='utf-8') as f:
            f.write(content)
    except UnicodeEncodeError as e:
        logger.warning(f"UTF-8编码失败，清理特殊字符: {file_path}, 错误: {e}")
        # 清理无法编码的字符
        clean_content = content.encode('utf-8', errors='ignore').decode('utf-8')
        with open(file_path, mode, encoding='utf-8') as f:
            f.write(clean_content)
        logger.info(f"已清理特殊字符并写入文件: {file_path}")

# 群聊信息缓存
group_chat_cache = {}  # {user_name: is_group_chat}
group_cache_lock = threading.Lock()

# 持续监听消息，并且收到消息后回复
wait = 1  # 设置1秒查看一次是否有新消息

# 获取程序根目录
root_dir = os.path.dirname(os.path.abspath(__file__))

# 动态配置获取函数
def get_dynamic_config(key, default_value=None):
    """动态从config.py文件获取最新配置值"""
    try:
        config_path = os.path.join(root_dir, 'config.py')
        if not os.path.exists(config_path):
            return default_value
        
        with open(config_path, 'r', encoding='utf-8') as f:
            content = f.read()
        
        # 使用正则表达式查找配置项
        pattern = rf"^{re.escape(key)}\s*=\s*(.+)$"
        match = re.search(pattern, content, re.M)
        if match:
            value_str = match.group(1).strip()
            # 处理常见的Python字面量
            if value_str.lower() in ('true', 'false'):
                return value_str.lower() == 'true'
            elif value_str.isdigit():
                return int(value_str)
            elif value_str.replace('.', '').isdigit():
                return float(value_str)
            else:
                # 尝试eval（注意：在生产环境中需要更安全的方法）
                try:
                    return eval(value_str)
                except:
                    return value_str.strip("'\"")
        return default_value
    except Exception as e:
        logger.warning(f"获取动态配置 {key} 失败: {e}")
        return default_value

def _resolve_api_key(value, *env_names):
    text = str(value or "").strip()
    if text.startswith("os.getenv("):
        text = ""
    if text:
        return text
    for env_name in env_names:
        env_value = os.getenv(str(env_name or "").strip(), "").strip()
        if env_value:
            return env_value
    return ""

def _is_openai_api_base_url(base_url: str) -> bool:
    normalized = str(base_url or "").strip().rstrip("/").lower()
    return normalized in ("https://api.openai.com/v1", "https://api.openai.com")

def _get_int_config(key, default_value):
    try:
        value = get_dynamic_config(key, globals().get(key, default_value))
        return int(value)
    except Exception:
        return int(default_value)

def _reply_length_limit_enabled():
    return bool(get_dynamic_config(
        'ENABLE_REPLY_LENGTH_LIMIT',
        globals().get('ENABLE_REPLY_LENGTH_LIMIT', False)
    ))

def _reply_style_guide_enabled():
    return bool(get_dynamic_config(
        'ENABLE_REPLY_STYLE_GUIDE',
        globals().get('ENABLE_REPLY_STYLE_GUIDE', True)
    ))

def _get_reply_length_limits():
    max_segments = max(1, _get_int_config('REPLY_MAX_SEGMENTS', 2))
    max_chars = max(1, _get_int_config('REPLY_MAX_TOTAL_CHARS', 15))
    return max_segments, max_chars

def build_reply_length_instruction():
    """生成阶段的回复风格约束，让模型自然少说，而不是事后粗暴截断。"""
    if not _reply_style_guide_enabled():
        return ""
    max_segments, max_chars = _get_reply_length_limits()
    return f"""

## 回复长度规则

- 像真人微信私聊一样回复，默认少说、自然、口语化。
- 默认只回 1 句短句；能用一句话解决就不要拆多条。
- 对方只发一句普通消息时，只回应最关键的一点，不要解释背景。
- 每个对话轮最多回复 {max_segments} 条消息，所有消息合计尽量不超过 {max_chars} 个中文字符。
- 不要主动列清单、分点、展开方案，除非对方明确要求。
- 如果需要追问信息，优先只问 1 个最关键问题。
- 只有用户明确要求“详细解释、展开讲、列方案、写文案”时，才可以略微展开。
- 如果使用反斜线分隔多条消息，分隔后的消息数也不能超过 {max_segments} 条。
""".strip()

def _knowledge_base_enabled():
    return bool(get_dynamic_config(
        'ENABLE_KNOWLEDGE_BASE',
        globals().get('ENABLE_KNOWLEDGE_BASE', True)
    ))

def _knowledge_auto_search_enabled():
    return bool(get_dynamic_config(
        'KNOWLEDGE_AUTO_SEARCH',
        get_dynamic_config(
            'ENABLE_KNOWLEDGE_AUTO_SEARCH',
            globals().get('KNOWLEDGE_AUTO_SEARCH', True)
        )
    ))

def _get_knowledge_db_path():
    db_path = str(get_dynamic_config(
        'KNOWLEDGE_DB_PATH',
        globals().get('KNOWLEDGE_DB_PATH', 'data/knowledge_base.db')
    ) or 'data/knowledge_base.db')
    if not os.path.isabs(db_path):
        db_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), db_path)
    return db_path

def _get_knowledge_top_k():
    return max(1, _get_int_config('KNOWLEDGE_TOP_K', 5))

def _get_knowledge_max_context_chars():
    return max(500, _get_int_config('KNOWLEDGE_MAX_CONTEXT_CHARS', 2500))

def _get_knowledge_min_score():
    return max(1, _get_int_config('KNOWLEDGE_MIN_SCORE', 8))

def _knowledge_scope_wall_enabled():
    return bool(get_dynamic_config(
        'ENABLE_KNOWLEDGE_SCOPE_WALL',
        globals().get('ENABLE_KNOWLEDGE_SCOPE_WALL', False)
    ))

def _normalize_knowledge_tags(value):
    if value is None:
        return []
    if isinstance(value, str):
        raw_items = re.split(r'[,，\n;；]+', value)
    elif isinstance(value, (list, tuple, set)):
        raw_items = value
    else:
        raw_items = []
    tags = []
    seen = set()
    for item in raw_items:
        tag = str(item or '').strip()
        normalized = kb.normalize_tag(tag) if hasattr(kb, 'normalize_tag') else tag.lower()
        if tag and normalized not in seen:
            tags.append(tag)
            seen.add(normalized)
    return tags

def _get_user_knowledge_tags(user_id: str):
    if not _knowledge_scope_wall_enabled():
        return None
    scopes = get_dynamic_config(
        'KNOWLEDGE_USER_TAG_SCOPES',
        globals().get('KNOWLEDGE_USER_TAG_SCOPES', globals().get('KNOWLEDGE_USER_SCOPES', {}))
    )
    user_key = str(user_id or '').strip()
    if isinstance(scopes, dict) and user_key in scopes:
        return _normalize_knowledge_tags(scopes.get(user_key))
    return []

def should_use_knowledge_base(message: str) -> bool:
    """Force a grounded answer only when the user explicitly asks for local material."""
    if not _knowledge_base_enabled():
        return False
    text = str(message or "").strip().lower()
    force_terms = (
        "知识库", "根据资料", "按资料", "文档里", "文件里", "上传的资料",
        "本地资料", "查资料", "from the knowledge base", "according to the document",
    )
    return any(term in text for term in force_terms)

def search_knowledge_base(query: str, top_k: Optional[int] = None, min_score: Optional[int] = None, user_id: Optional[str] = None):
    if not _knowledge_base_enabled():
        return []
    db_path = _get_knowledge_db_path()
    if not os.path.exists(db_path):
        logger.info(f"知识库数据库不存在，跳过检索: {db_path}")
        return []
    try:
        allowed_tags = _get_user_knowledge_tags(user_id or "")
        if allowed_tags is not None and not allowed_tags:
            logger.info(f"知识库范围墙已启用，用户 {user_id} 未配置可访问标签，跳过检索。")
            return []
        return kb.search_knowledge(
            db_path,
            query,
            top_k=top_k or _get_knowledge_top_k(),
            min_score=min_score if min_score is not None else _get_knowledge_min_score(),
            allowed_tags=allowed_tags,
        )
    except Exception as e:
        logger.warning(f"知识库检索失败: {e}", exc_info=True)
        return []

def format_knowledge_context(chunks):
    max_chars = _get_knowledge_max_context_chars()
    return kb.format_knowledge_context(chunks, max_chars=max_chars)

def build_knowledge_augmented_prompt(user_message: str, chunks):
    kb_context = format_knowledge_context(chunks)
    if kb_context:
        return f"""
用户消息：
{user_message}

以下是知识库检索到的可信资料：
---
{kb_context}
---

引用资料时只使用方括号短码，例如 [KB2.12]，不要输出完整文件名或长标题。

请根据角色设定自然回复用户，并严格遵守：
1. 资料中的事实、数字、规则与结论只能依据上面的知识库内容。
2. 知识库没有明确写到的内容，不要猜测或补写；直接说明资料暂未覆盖。
3. 如果资料之间冲突或版本不明，明确指出需要核对原文件或最新版本。
4. 回复保持自然简洁，只在关键结论后附短引用码。
""".strip()
    return f"""
用户消息：
{user_message}

用户明确要求依据本地知识库回答，但当前没有检索到可用资料。

请根据角色设定自然回复用户，并严格遵守：
1. 不要用常识或模型记忆补写资料内容。
2. 简短说明本地资料暂未命中，并追问文件名、主题、页码或更准确的关键词。
3. 不要为了给出答案而虚构来源。
""".strip()

# ---------------- Admin command: /admin hot ----------------
# 目标：无论是否在对话中，只要收到 /admin hot 指令，就优先执行（不走概率、不进入联网检测、不入队列）
ADMIN_CMD_PREFIX = "/admin"
HOT_SECTION_TITLE = "## 热更新叠加区域"

def _get_admin_nicknames():
    # 优先动态读取，避免修改 config.py 后必须重启
    admins = get_dynamic_config('BOT_ADMIN_NICKNAMES', None)
    if admins is None:
        # 兼容：config.py 可能没有该字段
        try:
            admins = BOT_ADMIN_NICKNAMES
        except Exception:
            admins = []
    # 规范成 list[str]
    if isinstance(admins, str):
        admins = [admins]
    if not isinstance(admins, (list, tuple)):
        admins = []
    return [str(x) for x in admins if x]

def _is_admin_sender(sender_name: str) -> bool:
    try:
        admins = _get_admin_nicknames()
        return str(sender_name) in admins
    except Exception:
        return False

def _get_admin_listen_users():
    return [name for name in _get_admin_nicknames() if name]

def _get_runtime_listen_users():
    enabled_map = get_dynamic_config('LISTEN_ENABLED_USERS', globals().get('LISTEN_ENABLED_USERS', {}))
    active_users = {name for name in user_names if _listen_user_enabled(name, enabled_map)}
    return active_users | set(_get_admin_listen_users())

def _normalize_listen_list(value):
    if not isinstance(value, (list, tuple)):
        return []
    normalized = []
    seen = set()
    for item in value:
        if not isinstance(item, (list, tuple)) or len(item) < 2:
            continue
        nickname = str(item[0]).strip()
        prompt_file = str(item[1]).strip()
        if not nickname or not prompt_file or nickname in seen:
            continue
        normalized.append([nickname, prompt_file])
        seen.add(nickname)
    return normalized

def _replace_config_value(key: str, value) -> bool:
    """原子更新 config.py 中的单个配置项，供运行中管理员指令使用。"""
    config_path = os.path.join(root_dir, 'config.py')
    lock_path = config_path + '.lock'
    try:
        with FileLock(lock_path):
            with open(config_path, 'r', encoding='utf-8') as f:
                lines = f.readlines()
            new_lines = []
            updated = False
            for line in lines:
                if re.match(rf'^\s*{re.escape(key)}\s*=', line):
                    new_lines.append(f"{key} = {repr(value)}\n")
                    updated = True
                else:
                    new_lines.append(line)
            if not updated:
                if new_lines and new_lines[-1].strip():
                    new_lines.append("\n")
                new_lines.append("# 运行中管理员指令补充\n")
                new_lines.append(f"{key} = {repr(value)}\n")
            tmp_path = config_path + '.tmp'
            with open(tmp_path, 'w', encoding='utf-8') as f:
                f.writelines(new_lines)
            shutil.move(tmp_path, config_path)
        globals()[key] = value
        return True
    except Exception as e:
        logger.error(f"[ADMIN] 更新配置 {key} 失败: {e}", exc_info=True)
        return False

def _prompt_file_exists(prompt_file: str) -> bool:
    safe_prompt = str(prompt_file or '').strip()
    if not safe_prompt:
        return False
    return os.path.exists(os.path.join(root_dir, 'prompts', f'{safe_prompt}.md'))

def _parse_admin_add_user_args(arg_text: str):
    text = str(arg_text or '').strip()
    if not text:
        return None, None
    if '|' in text:
        nickname, prompt_file = text.split('|', 1)
        return nickname.strip(), prompt_file.strip()
    parts = text.split()
    if len(parts) < 2:
        return None, None
    return parts[0].strip(), parts[1].strip()

def _admin_add_listen_user(nickname: str, prompt_file: str) -> str:
    nickname = str(nickname or '').strip()
    prompt_file = str(prompt_file or '').strip()
    if not nickname or not prompt_file:
        return "用法：/admin add_user 好友昵称 prompt名；昵称含空格时用：/admin add_user 好友昵称 | prompt名"
    if not _prompt_file_exists(prompt_file):
        return f"Prompt 不存在：prompts/{prompt_file}.md"

    try:
        current_list = _normalize_listen_list(get_dynamic_config('LISTEN_LIST', LISTEN_LIST))
        found = False
        for item in current_list:
            if item[0] == nickname:
                item[1] = prompt_file
                found = True
                break
        if not found:
            current_list.append([nickname, prompt_file])

        with wx_operation_lock:
            current_listening = set(getattr(wx, 'listen', {}).keys())
        if nickname not in current_listening:
            logger.info(f"[ADMIN] 正在热添加监听用户: {nickname}")
            listen_result = _wx_add_listener(nickname)
            if not listen_result:
                return f"添加监听失败：{nickname}。请确认已通过好友，且昵称/备注完全一致。"

        if nickname not in user_names:
            user_names.append(nickname)
        prompt_mapping[nickname] = prompt_file
        enabled_map = get_dynamic_config('LISTEN_ENABLED_USERS', globals().get('LISTEN_ENABLED_USERS', {}))
        if not isinstance(enabled_map, dict):
            enabled_map = {}
        enabled_map[nickname] = True
        _replace_config_value('LISTEN_ENABLED_USERS', enabled_map)
        reset_user_timer(nickname)
        if not _replace_config_value('LISTEN_LIST', current_list):
            return f"已临时监听 {nickname}，但写入 config.py 失败，重启后会丢失。"
        logger.info(f"[ADMIN] 已热添加用户 {nickname}，Prompt={prompt_file}")
        return f"已添加并开始监听：{nickname}（Prompt：{prompt_file}）"
    except Exception as e:
        logger.error(f"[ADMIN] 热添加监听用户失败: {e}", exc_info=True)
        return f"添加失败：{e}"

def _admin_list_users() -> str:
    current_list = _normalize_listen_list(get_dynamic_config('LISTEN_LIST', LISTEN_LIST))
    if not current_list:
        return "当前服务对象列表为空。"
    lines = ["当前服务对象："]
    enabled_map = get_dynamic_config('LISTEN_ENABLED_USERS', globals().get('LISTEN_ENABLED_USERS', {}))
    for nickname, prompt_file in current_list:
        listening = nickname in set(getattr(wx, 'listen', {}).keys())
        enabled = _listen_user_enabled(nickname, enabled_map)
        status = '已停用' if not enabled else ('监听中' if listening else '未监听')
        lines.append(f"- {nickname} / {prompt_file} / {status}")
    return "\n".join(lines[:30])


def _admin_send_message(who: str, text: str):
    """管理员指令的即时回复：不入队列，直接发微信消息。"""
    try:
        if not text:
            return
        # 参考 send_reply 的发送逻辑，但更轻量（不模拟打字，不做分段）
        for attempt in range(3):
            try:
                time.sleep(0.1)
                logger.info(f"[ADMIN] 发送给 {who}: {repr(text[:200])}")
                _wx_send_msg(who, text)
                return
            except Exception as e:
                if attempt == 2:
                    logger.error(f"[ADMIN] SendMsg失败（已重试3次）: {e}", exc_info=True)
                else:
                    time.sleep(0.3)
    except Exception as e:
        logger.error(f"[ADMIN] _admin_send_message异常: {e}", exc_info=True)
def _get_prompt_path_for_user(user_id: str) -> str:
    prompt_file = prompt_mapping.get(user_id, user_id)
    return os.path.join(root_dir, 'prompts', f'{prompt_file}.md')

def _ensure_hot_section_exists(prompt_content: str) -> str:
    if HOT_SECTION_TITLE in prompt_content:
        return prompt_content
    # 如果 prompt 有“记忆片段”，把热更新区插在记忆片段之前，避免被“移除记忆片段逻辑”裁掉
    memory_marker = "## 记忆片段"
    hot_block = (
        "\n\n" + HOT_SECTION_TITLE + "\n"
        "（此区域由 /admin hot 动态追加，重启后仍保留；越往下优先级越高）\n"
    )
    if memory_marker in prompt_content:
        head, tail = prompt_content.split(memory_marker, 1)
        head = head.rstrip()
        return head + hot_block + "\n\n" + memory_marker + tail
    return prompt_content.rstrip() + hot_block

def _append_hot_rule(user_id: str, rule_text: str) -> str:
    prompt_path = _get_prompt_path_for_user(user_id)
    if not os.path.exists(prompt_path):
        return f"❌ Prompt 文件不存在：{prompt_path}"
    raw = safe_read_file_with_encoding(prompt_path, fallback_content="")
    raw = _ensure_hot_section_exists(raw)
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    block = f"\n- [{ts}] {rule_text.strip()}\n"
    # 追加到热更新区末尾：简单做法是直接在文件末尾追加；如果热更新区不在末尾，也能工作（规则仍在热更新区之后）
    # 为保证追加发生在热更新区内：我们定位热更新区标题，追加到其后（直到下一个二级标题或文末）
    try:
        lines = raw.splitlines(True)
        out = []
        i = 0
        inserted = False
        while i < len(lines):
            out.append(lines[i])
            if not inserted and lines[i].strip() == HOT_SECTION_TITLE:
                # 跳过标题行后，继续收集，直到遇到下一个 '## ' 标题（且不是热更新标题本身）
                i += 1
                # 先把紧随其后的说明行也写入
                while i < len(lines) and (lines[i].strip() == "" or not lines[i].lstrip().startswith("## ")):
                    out.append(lines[i])
                    i += 1
                # 这里插入新规则（在下一个 section 前）
                out.append(block)
                inserted = True
                continue
            i += 1
        if not inserted:
            # 理论上不会发生：已 ensure 过
            out.append("\n" + HOT_SECTION_TITLE + "\n" + block)
        new_content = "".join(out)
    except Exception:
        new_content = raw + "\n" + block
    safe_write_file_with_encoding(prompt_path, new_content, mode='w')
    return "✅ 已追加热更新规则。"

def _show_hot_rules(user_id: str) -> str:
    prompt_path = _get_prompt_path_for_user(user_id)
    if not os.path.exists(prompt_path):
        return f"❌ Prompt 文件不存在：{prompt_path}"
    raw = safe_read_file_with_encoding(prompt_path, fallback_content="")
    if HOT_SECTION_TITLE not in raw:
        return "（当前没有热更新叠加区域）"
    # 抽取热更新区块：从标题到下一个 '## ' 或文末
    lines = raw.splitlines()
    start = None
    for i, ln in enumerate(lines):
        if ln.strip() == HOT_SECTION_TITLE:
            start = i
            break
    if start is None:
        return "（当前没有热更新叠加区域）"
    end = len(lines)
    for j in range(start + 1, len(lines)):
        if lines[j].lstrip().startswith("## ") and lines[j].strip() != HOT_SECTION_TITLE:
            end = j
            break
    snippet = "\n".join(lines[start:end]).strip()
    return snippet if snippet else "（热更新叠加区域为空）"

def _clear_hot_rules(user_id: str) -> str:
    prompt_path = _get_prompt_path_for_user(user_id)
    if not os.path.exists(prompt_path):
        return f"❌ Prompt 文件不存在：{prompt_path}"
    raw = safe_read_file_with_encoding(prompt_path, fallback_content="")
    raw = _ensure_hot_section_exists(raw)
    lines = raw.splitlines(True)
    out = []
    i = 0
    cleared = False
    while i < len(lines):
        ln = lines[i]
        if ln.strip() == HOT_SECTION_TITLE and not cleared:
            out.append(ln)
            i += 1
            # 保留标题后紧跟的说明/空行，直到遇到下一个 '## '（二级标题）或文末
            while i < len(lines) and (lines[i].strip() == "" or not lines[i].lstrip().startswith("## ")):
                # 仅保留第一行说明（若有），其余清空
                if "（此区域由 /admin hot" in lines[i]:
                    out.append(lines[i])
                i += 1
            # 写一个换行，表示清空完毕
            out.append("\n")
            cleared = True
            continue
        out.append(ln)
        i += 1
    safe_write_file_with_encoding(prompt_path, "".join(out), mode='w')
    return "✅ 已清空热更新叠加区域。"

def _admin_help_text() -> str:
    text = (
        "管理员命令\n"
        "---\n"
        "/help 或 /帮助\n查看本帮助\n"
        "---\n"
        "/添加用户 好友昵称 prompt名\n热添加聊天对象并开始监听\n示例：/添加用户 张三 example\n"
        "---\n"
        "/admin add_user 好友昵称 | prompt名\n昵称含空格时使用\n示例：/admin add_user 张 三 | example\n"
        "---\n"
        "/用户列表 或 /admin list_users\n查看服务对象列表\n"
        "---\n"
        "/admin hot 规则文本\n给当前聊天对应 Prompt 追加临时规则\n"
        "---\n"
        "/admin hot_show\n查看当前聊天的临时规则\n"
        "---\n"
        "/admin hot_clear\n清空当前聊天的临时规则\n"
        "---\n"
        "/重启 或 /re\n重启 Bot\n"
        "---\n"
        "/关闭主动消息 或 /da\n关闭主动消息\n"
        "---\n"
        "/开启主动消息 或 /ea\n开启主动消息\n"
        "---\n"
        "/清除临时记忆 或 /cl\n清除当前聊天临时记忆\n"
        "---\n"
        "/总结 或 /ms\n立即做一次记忆总结"
    )
    return text


jm_download_max_workers = max(1, int(globals().get("JM_DOWNLOAD_MAX_CONCURRENT", 1)))
if get_dynamic_config('LOW_RESOURCE_MODE', globals().get('LOW_RESOURCE_MODE', False)):
    jm_download_max_workers = 1
jm_download_executor = ThreadPoolExecutor(
    max_workers=jm_download_max_workers,
    thread_name_prefix="JmDownload",
)
jm_download_active_ids = set()
jm_download_active_lock = threading.RLock()
jm_file_send_lock = threading.Lock()
jm_download_tasks = {}
JM_TASK_KEEP_SECONDS = 3600


def _jm_task_now() -> float:
    return time.time()


def _jm_format_elapsed(seconds: float) -> str:
    seconds = max(0, int(seconds or 0))
    minutes, sec = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}小时{minutes}分"
    if minutes:
        return f"{minutes}分{sec}秒"
    return f"{sec}秒"


def _jm_cleanup_old_tasks_locked() -> None:
    now = _jm_task_now()
    for album_id in list(jm_download_tasks.keys()):
        task = jm_download_tasks[album_id]
        if task.get("status") in ("completed", "failed") and now - float(task.get("finished_at") or now) > JM_TASK_KEEP_SECONDS:
            jm_download_tasks.pop(album_id, None)


def _jm_update_task(album_id: str, **updates) -> None:
    with jm_download_active_lock:
        task = jm_download_tasks.setdefault(str(album_id), {"album_id": str(album_id)})
        task.update(updates)
        task["updated_at"] = _jm_task_now()


def _jm_progress_callback(album_id: str):
    def callback(stage: str = "", message: str = "", **extra):
        updates = {"stage": stage or "", "message": message or ""}
        updates.update(extra)
        if stage in ("preparing", "downloading"):
            updates["status"] = "downloading"
        elif stage in ("images_ready", "pdf", "pdf_ready"):
            updates["status"] = "packaging"
        _jm_update_task(album_id, **updates)
    return callback


def _jm_task_status_label(task) -> str:
    status = task.get("status", "")
    return {
        "queued": "排队中",
        "downloading": "下载中",
        "packaging": "生成PDF",
        "sending": "发送中",
        "completed": "已完成",
        "failed": "失败",
    }.get(status, status or "未知")


def _jm_task_queue_position_locked(album_id: str):
    queued = [
        task for task in sorted(jm_download_tasks.values(), key=lambda item: item.get("requested_at") or 0)
        if task.get("status") == "queued"
    ]
    for index, task in enumerate(queued, start=1):
        if task.get("album_id") == str(album_id):
            return index, len(queued)
    return None, len(queued)


def _jm_format_task_line(task, include_detail: bool = True) -> str:
    album_id = task.get("album_id", "")
    status = _jm_task_status_label(task)
    message = task.get("message") or task.get("stage") or ""
    requested_at = float(task.get("requested_at") or _jm_task_now())
    elapsed_from = float(task.get("started_at") or requested_at)
    elapsed = _jm_format_elapsed(_jm_task_now() - elapsed_from)
    details = []
    if task.get("image_count"):
        details.append(f"{task.get('image_count')}图")
    if task.get("pdf_size_mb"):
        details.append(f"{task.get('pdf_size_mb')}MB")
    if task.get("status") == "queued":
        with jm_download_active_lock:
            pos, total = _jm_task_queue_position_locked(album_id)
        if pos:
            details.append(f"排队 {pos}/{total}")
    if include_detail and message:
        details.append(str(message))
    detail_text = f"（{'，'.join(details)}）" if details else ""
    return f"JM{album_id}：{status}{detail_text}，已用 {elapsed}"


def _jm_format_status_message(album_id: str = None) -> str:
    with jm_download_active_lock:
        _jm_cleanup_old_tasks_locked()
        tasks = [dict(task) for task in sorted(jm_download_tasks.values(), key=lambda item: item.get("requested_at") or 0)]

    active = [task for task in tasks if task.get("status") in ("queued", "downloading", "packaging", "sending")]
    if album_id:
        exact = next((task for task in tasks if task.get("album_id") == str(album_id)), None)
        if exact:
            lines = [_jm_format_task_line(exact)]
            if active:
                lines.append("---")
                lines.append("当前JM队列")
                lines.extend(_jm_format_task_line(task, include_detail=False) for task in active[:8])
            return "\n".join(lines)
        return f"没有找到 JM{album_id} 的下载任务。"

    if not active:
        recent = [task for task in tasks if task.get("status") in ("completed", "failed")][-5:]
        if not recent:
            return "当前没有 JM 下载任务。"
        lines = ["当前没有进行中的 JM 下载任务。", "---", "最近任务"]
        lines.extend(_jm_format_task_line(task, include_detail=False) for task in recent)
        return "\n".join(lines)

    lines = ["当前JM下载队列"]
    lines.extend(_jm_format_task_line(task) for task in active[:10])
    if len(active) > 10:
        lines.append(f"还有 {len(active) - 10} 个任务未显示。")
    return "\n".join(lines)


def _extract_jm_album_id_from_at_message(raw_content: str) -> Optional[str]:
    """群聊中仅响应 @机器人 jm123456。"""
    text = _strip_jm_group_at_prefix(raw_content)
    if not text:
        return None
    match = re.match(r"^\s*/?jm\s*(\d{1,10})\s*$", text, flags=re.IGNORECASE)
    return match.group(1) if match else None


def _send_jm_text(who: str, text: str) -> None:
    try:
        _wx_send_msg(who, text)
    except Exception as exc:
        logger.error(f"发送 JM 状态消息失败: {who}, 错误: {exc}", exc_info=True)


def _send_jm_pdf(who: str, pdf_path: str) -> bool:
    with jm_file_send_lock:
        for attempt in range(3):
            try:
                if _wx_send_file(who, pdf_path):
                    return True
            except Exception as exc:
                logger.warning(f"发送 JM PDF 第 {attempt + 1} 次失败: {exc}")
            if attempt < 2:
                time.sleep(1)
    return False


def _strip_jm_group_at_prefix(raw_content: str) -> Optional[str]:
    if not raw_content:
        return None
    text = str(raw_content or "").strip()
    aliases = []
    if ROBOT_WX_NAME:
        aliases.append(str(ROBOT_WX_NAME).strip())
    aliases.extend(["bot", "机器人", "機器人"])
    aliases = [alias for alias in dict.fromkeys(aliases) if alias]

    no_separator_prefixes = ("jm", "/jm", "我要", "我想看", "想看", "看", "来点", "推荐", "找", "搜")
    for alias in aliases:
        escaped_alias = re.escape(alias)
        with_separator = re.match(
            rf"^\s*@?{escaped_alias}[\s\u2005:：,，]+(.+?)\s*$",
            text,
            flags=re.IGNORECASE | re.DOTALL,
        )
        if with_separator:
            return with_separator.group(1).strip()

        without_separator = re.match(
            rf"^\s*@?{escaped_alias}(.+?)\s*$",
            text,
            flags=re.IGNORECASE | re.DOTALL,
        )
        if without_separator:
            rest = without_separator.group(1).strip()
            if rest and rest.lower().startswith(no_separator_prefixes):
                return rest

    return None

def _strip_group_at_mention(content, robot_name=None, mention_aliases=None):
    text = str(content or "")
    names = []

    configured_name = robot_name
    if configured_name is None:
        configured_name = globals().get("ROBOT_WX_NAME", "")
    if str(configured_name or "").strip():
        names.append(str(configured_name).strip().lstrip("@"))

    aliases = mention_aliases
    if aliases is None:
        aliases = [
            str(keyword).strip()[1:]
            for keyword in globals().get("GROUP_KEYWORD_LIST", [])
            if str(keyword).strip().startswith("@")
        ]
    names.extend(str(alias or "").strip().lstrip("@") for alias in aliases)

    unique_names = sorted({name for name in names if name}, key=len, reverse=True)
    for name in unique_names:
        pattern = re.compile(
            rf"@{re.escape(name)}(?=$|[\s\u2005\u00a0])"
            rf"[\s\u2005\u00a0]*",
            re.IGNORECASE,
        )
        match = pattern.search(text)
        if not match:
            continue
        stripped = f"{text[:match.start()]}{text[match.end():]}"
        stripped = re.sub(r"[\s\u2005\u00a0]+", " ", stripped).strip()
        return True, stripped
    return False, text

def _strip_group_start_keyword(content: str, keywords) -> tuple:
    text = str(content or "")
    stripped_left = text.lstrip()
    for keyword in keywords or []:
        keyword_text = str(keyword or "").strip()
        if not keyword_text or keyword_text.startswith("@"):
            continue
        if not stripped_left.lower().startswith(keyword_text.lower()):
            continue
        next_char = stripped_left[len(keyword_text):len(keyword_text) + 1]
        if (
            keyword_text.isascii()
            and keyword_text[-1:].isalnum()
            and next_char
            and next_char.isascii()
            and next_char.isalnum()
        ):
            continue
        remaining = stripped_left[len(keyword_text):].lstrip(" \t:：,，。.!！?？-—")
        return True, remaining.strip()
    return False, text


def _parse_jm_recommend_command(raw_content: str, is_group_chat: bool):
    text = str(raw_content or "").strip()
    if is_group_chat:
        text = _strip_jm_group_at_prefix(text)
        if not text:
            return None

    normalized = re.sub(r"\s+", " ", text).strip()
    compact = re.sub(r"\s+", "", normalized).lower()
    if not compact.startswith(("jm推荐", "/jm推荐", "jm榜单", "/jm榜单", "jm排行", "/jm排行", "jmrank", "/jmrank", "jmrecommend", "/jmrecommend")):
        if not compact.startswith(("jm日榜", "/jm日榜", "jm周榜", "/jm周榜", "jm月榜", "/jm月榜")):
            return None

    ranking = get_dynamic_config('JM_RECOMMEND_RANKING', globals().get('JM_RECOMMEND_RANKING', 'day'))
    category = get_dynamic_config('JM_RECOMMEND_CATEGORY', globals().get('JM_RECOMMEND_CATEGORY', 'all'))
    count = get_dynamic_config('JM_RECOMMEND_COUNT', globals().get('JM_RECOMMEND_COUNT', 5))

    command_body = re.sub(r"^/?jm\s*", "", normalized, flags=re.IGNORECASE).strip()
    command_body = re.sub(r"^(推荐|榜单|排行|rank|recommend)\s*", "", command_body, flags=re.IGNORECASE).strip()

    if "月榜" in compact or re.search(r"\b(month|monthly|month榜)\b", normalized, flags=re.IGNORECASE):
        ranking = "month"
    elif "周榜" in compact or re.search(r"\b(week|weekly|week榜)\b", normalized, flags=re.IGNORECASE):
        ranking = "week"
    elif "日榜" in compact or re.search(r"\b(day|daily|day榜)\b", normalized, flags=re.IGNORECASE):
        ranking = "day"

    tokens = command_body.split()
    for token in tokens:
        token_lower = token.lower()
        if token in ("日榜", "日") or token_lower in ("day", "daily"):
            ranking = "day"
        elif token in ("周榜", "周") or token_lower in ("week", "weekly"):
            ranking = "week"
        elif token in ("月榜", "月") or token_lower in ("month", "monthly"):
            ranking = "month"
        elif token.isdigit():
            count = int(token)
        elif token not in ("推荐", "榜单", "排行", "rank", "recommend"):
            category = token

    return {
        "ranking": ranking,
        "category": category,
        "count": max(1, min(10, int(count or 5))),
    }


def _parse_jm_status_command(raw_content: str, is_group_chat: bool):
    text = str(raw_content or "").strip()
    if is_group_chat:
        text = _strip_jm_group_at_prefix(text)
        if not text:
            return None
    compact = re.sub(r"\s+", "", text).lower()
    if compact in ("jm进度", "/jm进度", "jm队列", "/jm队列", "jm列表", "/jm列表", "jm状态", "/jm状态", "jmstatus", "/jmstatus", "jmqueue", "/jmqueue"):
        return {"album_id": None}
    match = re.match(r"^/?jm\s*(?:进度|队列|列表|状态|status|queue)\s*(\d{1,10})?\s*$", text, flags=re.IGNORECASE)
    if match:
        return {"album_id": match.group(1)}
    return None


def _clean_jm_natural_query_text(text: str, max_chars: int = 80) -> str:
    text = str(text or "").strip()
    text = re.sub(r"\s+", " ", text).strip(" ：:，,。.!！?？")
    leading_patterns = (
        r"^@?(?:bot|机器人|機器人)\s*",
        r"^/?jm\s*",
        r"^(?:search|find|title|name|id|no|番号|搜|搜索|查|找|标题|名字|名稱)\s*",
        r"^(?:一下|一下子|看看|帮我|幫我|给我|給我|麻烦|麻煩|来点|來點)\s*",
        r"^(?:一点|一點|一些|几个|幾個|几本|幾本|几篇|幾篇|点|點)\s*",
        r"^(?:我想看一下|我想看看|我想看|我想找一下|我想找|我想搜一下|我想搜|我想要|我要看|我要|想看一下|想看看|想看|想找|想搜|要看|帮我找|幫我找|帮我搜|幫我搜|给我找|給我找)\s*",
        r"^(?:top|前)\s*\d{1,2}\s*",
    )
    changed = True
    while changed:
        changed = False
        for pattern in leading_patterns:
            new_text = re.sub(pattern, "", text, flags=re.IGNORECASE).strip()
            if new_text != text:
                text = new_text
                changed = True

    trailing_patterns = (
        r"(?:有(?:什么|什麼)?)?(?:的|の)?(?:本子|漫画|漫畫|作品|同人|资源|資源|推荐|推薦|列表)\s*$",
        r"(?:的|の)?(?:本|漫)\s*$",
        r"(?:有(?:什么|什麼)(?:作品|本子|漫画|漫畫)?)\s*$",
        r"(?:相关|相關|类似|類似)\s*$",
        r"(?:的|の)\s*$",
    )
    changed = True
    while changed:
        changed = False
        for pattern in trailing_patterns:
            new_text = re.sub(pattern, "", text, flags=re.IGNORECASE).strip(" ：:，,。.!！?？")
            if new_text != text:
                text = new_text
                changed = True
    return text[:max_chars]


def _clean_jm_title_query(text: str) -> str:
    return _clean_jm_natural_query_text(text, max_chars=80)


def _parse_jm_title_search_count(text: str, default_value: int = 5) -> int:
    text = str(text or "")
    match = re.search(r"(?:top|前)\s*(\d{1,2})", text, flags=re.IGNORECASE)
    if match:
        return max(1, min(10, int(match.group(1))))
    return default_value


def _parse_jm_title_search_command(raw_content: str, is_group_chat: bool):
    text = str(raw_content or "").strip()
    if is_group_chat:
        text = _strip_jm_group_at_prefix(text)
        if not text:
            return None

    normalized = re.sub(r"\s+", " ", text).strip()
    compact = re.sub(r"\s+", "", normalized).lower()
    search_prefixes = (
        "jmsearch", "/jmsearch", "jmfind", "/jmfind", "jmtitle", "/jmtitle",
        "jmname", "/jmname", "jm搜", "/jm搜", "jm搜索", "/jm搜索",
        "jm查", "/jm查", "jm找", "/jm找", "jm标题", "/jm标题",
        "jm名字", "/jm名字", "jm名稱", "/jm名稱", "jm番号", "/jm番号",
    )
    if not compact.startswith(search_prefixes):
        match = re.match(
            r"^/?jm\s+(?:search|find|title|name|id|no|番号|搜|搜索|查|找|标题|名字|名稱)\s+(.+)$",
            normalized,
            flags=re.IGNORECASE,
        )
        if not match:
            return None
        query = _clean_jm_title_query(match.group(1))
    else:
        query = _clean_jm_title_query(normalized)

    if not query or query.isdigit():
        return None

    return {
        "query": query,
        "count": _parse_jm_title_search_count(normalized, 5),
    }

def _split_jm_config_list(value):
    if isinstance(value, str):
        raw_items = re.split(r'[,，\n;；]+', value)
    elif isinstance(value, (list, tuple, set)):
        raw_items = value
    else:
        raw_items = []
    result = []
    seen = set()
    for item in raw_items:
        text = str(item or "").strip()
        if text and text not in seen:
            result.append(text)
            seen.add(text)
    return result


def _jm_nl_in_scope(raw_content: str, who: str, sender: str, is_group_chat: bool):
    if not get_dynamic_config('ENABLE_JM_NATURAL_LANGUAGE', globals().get('ENABLE_JM_NATURAL_LANGUAGE', False)):
        return False, None
    allowed_chats = _split_jm_config_list(get_dynamic_config('JM_NL_ALLOWED_CHATS', globals().get('JM_NL_ALLOWED_CHATS', [])))
    if not allowed_chats or str(who or "").strip() not in allowed_chats:
        return False, None
    if not is_group_chat and get_dynamic_config('JM_NL_LIMIT_SENDERS', globals().get('JM_NL_LIMIT_SENDERS', False)):
        allowed_senders = _split_jm_config_list(get_dynamic_config('JM_NL_ALLOWED_SENDERS', globals().get('JM_NL_ALLOWED_SENDERS', [])))
        if not allowed_senders or str(sender or "").strip() not in allowed_senders:
            return False, None

    content = str(raw_content or "").strip()
    if is_group_chat and get_dynamic_config('JM_NL_REQUIRE_GROUP_AT', globals().get('JM_NL_REQUIRE_GROUP_AT', True)):
        stripped = _strip_jm_group_at_prefix(content)
        if not stripped:
            return False, None
        content = stripped
    return True, content


def _jm_should_check_sender_permission(is_group_chat: bool) -> bool:
    if is_group_chat:
        return False
    return bool(get_dynamic_config('JM_DOWNLOAD_ADMIN_ONLY', globals().get('JM_DOWNLOAD_ADMIN_ONLY', True)))


def _looks_like_jm_natural_language(text: str) -> bool:
    compact = re.sub(r"\s+", "", str(text or "").lower())
    if not compact:
        return False
    signals = (
        "jm", "漫画", "本子", "作品", "作者", "画师", "有什么",
        "想看", "看一下", "找一下", "搜一下", "搜索", "推荐", "排行",
        "tag", "标签", "日榜", "周榜", "月榜",
    )
    if any(signal.lower() in compact for signal in signals):
        return True
    if re.search(r"[\u3040-\u30ff]{2,}", compact):
        return any(word in compact for word in ("作品", "作者", "漫画", "本", "看", "找", "搜"))
    return False


def _classify_jm_natural_language_intent(text: str):
    prompt = f"""
你是一个隐藏 JM 漫画工具的语义意图路由器。
你的任务不是复述用户原文，而是理解用户真正想搜索/推荐的主题词。
只返回一个 JSON 对象，不要 Markdown，不要解释。

可选 action：
- "title_search"：用户想按作品名、作者、画师、社团、IP、角色或关键词搜索。
- "tag_recommend"：用户想按题材/tag/属性推荐。
- "ranking"：用户想看日榜、周榜、月榜或笼统推荐榜。
- "status"：用户想看 JM 下载队列、进度或状态。
- "none"：不是 JM 相关请求。

语义抽取规则：
- 绝对不要选择下载动作。自然语言只能搜索/推荐/查状态；下载必须由用户手动发送 jm<ID>。
- query/tag 只放“真正主题词”，不要带请求语气、数量词、动词、连接词、泛称。
- “一点、一些、几个、帮我、我想看、找、搜、的、の、本子、漫画、作品、资源、推荐”等通常不是主题词。
- 如果用户说“帮我找一点原神的本子”，query/tag 应为“原神”，不要是“一点原神”或“原神的”。
- 如果用户说“我想看一下ももこ有什么作品”，query 应为“ももこ”。
- 如果用户说“来点女仆点击前三”，这是 tag_recommend，tag 为“女仆”，sort_by 为 "view"，count 为 3。
- 如果用户说“想看喜爱前三的原神”，tag/query 为“原神”，sort_by 为 "like"，count 为 3。
- tag_recommend 中，用户提到喜爱/喜欢/点赞/收藏/favorite/like 时 sort_by="like"，否则 sort_by="view"。
- ranking 中，ranking 只能是 "day"、"week"、"month"，默认 "day"。
- confidence 必须是 0 到 1。

JSON schema:
{{
  "is_jm_intent": true,
  "action": "title_search",
  "query": "",
  "tag": "",
  "ranking": "day",
  "sort_by": "view",
  "count": 5,
  "confidence": 0.0
}}

用户消息：
{text[:500]}
""".strip()
    raw = get_deepseek_response(prompt, user_id="jm_natural_language_router", store_context=False)
    data = _extract_json_object_from_text(raw)
    if not isinstance(data, dict):
        logger.info(f"JM natural-language router returned no JSON: {str(raw)[:180]}")
        return None
    return data


def _handle_jm_natural_language_if_any(raw_content: str, who: str, sender: str, is_group_chat: bool) -> bool:
    in_scope, content = _jm_nl_in_scope(raw_content, who, sender, is_group_chat)
    if not in_scope:
        return False
    if not _looks_like_jm_natural_language(content):
        return False
    try:
        intent = _classify_jm_natural_language_intent(content)
        if not intent or not intent.get("is_jm_intent"):
            return False
        confidence = float(intent.get("confidence") or 0)
        min_confidence = float(get_dynamic_config('JM_NL_MIN_CONFIDENCE', globals().get('JM_NL_MIN_CONFIDENCE', 0.75)) or 0.75)
        if confidence < min_confidence:
            logger.info(f"JM natural-language intent below threshold: {confidence} < {min_confidence}")
            return False

        action = str(intent.get("action") or "none").strip().lower()
        count = max(1, min(10, int(intent.get("count") or 5)))
        if action == "title_search":
            query = _clean_jm_title_query(intent.get("query") or content)
            if not query or query.isdigit():
                return False
            _send_jm_text(who, f"Searching JM title: {query}")
            _send_jm_title_search_now(who, query=query, count=count)
            return True
        if action == "tag_recommend":
            tag = _clean_jm_tag_text(intent.get("tag") or intent.get("query") or content)
            if not tag:
                return False
            sort_by = str(intent.get("sort_by") or "view").strip().lower()
            if sort_by not in ("view", "like"):
                sort_by = "view"
            _send_jm_text(who, f"正在按标签搜索：{tag}")
            _send_jm_tag_recommendation_now(who, tag=tag, sort_by=sort_by, count=min(count, 5))
            return True
        if action == "ranking":
            ranking = str(intent.get("ranking") or "day").strip().lower()
            if ranking not in ("day", "week", "month"):
                ranking = "day"
            _send_jm_text(who, "正在获取 JM 推荐列表...")
            _send_jm_recommendation_now(who, ranking=ranking, count=count)
            return True
        if action == "status":
            _send_jm_text(who, _jm_format_status_message())
            return True
        return False
    except Exception as exc:
        logger.error(f"JM natural-language intent handling failed: {exc}", exc_info=True)
        _send_jm_text(who, f"JM 搜索识别失败：{str(exc)[:120]}")
        return True


def _parse_small_count_token(text: str, default_value: int = 3) -> int:
    text = str(text or "")
    if re.search(r"前三|前3|top\s*3", text, flags=re.IGNORECASE):
        return 3
    if re.search(r"前五|前5|top\s*5", text, flags=re.IGNORECASE):
        return 5
    match = re.search(r"(\d{1,2})", text)
    if match:
        return max(1, min(10, int(match.group(1))))
    return default_value


def _clean_jm_tag_text(text: str) -> str:
    text = str(text or "").strip()
    text = re.sub(r"^/?jm\s*", "", text, flags=re.IGNORECASE).strip()
    text = re.sub(r"^(tag|标签|搜标签|按标签|找标签)\s*", "", text, flags=re.IGNORECASE).strip()
    text = re.sub(r"(点击|观看|喜爱|喜欢|点赞|收藏|favorite|favorites|fav|like|likes|view|views|click|clicks|top|前\d+|前三|前五|\d+)", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"(推荐|想看|看看|来点|找|搜|搜索|给我|我要|我想看|漫画|本子|本|tag|标签)", " ", text)
    text = _clean_jm_natural_query_text(text, max_chars=24)
    text = re.sub(r"\s+", " ", text).strip(" ，,。.")
    return text[:24]


def _parse_jm_tag_recommend_command(raw_content: str, is_group_chat: bool):
    text = str(raw_content or "").strip()
    if is_group_chat:
        text = _strip_jm_group_at_prefix(text)
        if not text:
            return None

    normalized = re.sub(r"\s+", " ", text).strip()
    compact = re.sub(r"\s+", "", normalized).lower()
    sort_by = "view"
    if any(word in compact for word in ("喜爱", "喜欢", "点赞", "收藏", "favorite", "fav", "likes", "like")):
        sort_by = "like"
    elif any(word in compact for word in ("点击", "观看", "view", "views", "click", "clicks")):
        sort_by = "view"

    count = _parse_small_count_token(normalized, 3)
    tag = None

    explicit_patterns = [
        r"^/?jm\s+(?:tag|标签|搜标签|按标签)\s+(.+)$",
        r"^/?jm(?:tag|标签)\s*(.+)$",
    ]
    for pattern in explicit_patterns:
        match = re.match(pattern, normalized, flags=re.IGNORECASE)
        if match:
            tag = _clean_jm_tag_text(match.group(1))
            break

    if tag is None:
        natural_patterns = [
            r"(?:我想看|我要看|我要|要看|想看|看看|来点|推荐|找|搜|搜索)(.+?)(?:本子|本|漫画|tag|标签|$)",
            r"^/?jm\s+(.+?)(?:本子|本|漫画|tag|标签|$)",
        ]
        for pattern in natural_patterns:
            match = re.search(pattern, normalized, flags=re.IGNORECASE)
            if match:
                tag = _clean_jm_tag_text(match.group(1))
                break

    if not tag:
        return None

    trigger_words = ("jm", "本", "本子", "漫画", "tag", "标签", "想看", "来点", "推荐", "搜索", "搜")
    if not any(word.lower() in compact for word in trigger_words):
        return None

    return {
        "tag": tag,
        "sort_by": sort_by,
        "count": count,
    }


def _send_jm_recommendation_now(who: str, ranking=None, category=None, count=None) -> None:
    ranking = ranking or get_dynamic_config('JM_RECOMMEND_RANKING', globals().get('JM_RECOMMEND_RANKING', 'day'))
    category = category or get_dynamic_config('JM_RECOMMEND_CATEGORY', globals().get('JM_RECOMMEND_CATEGORY', 'all'))
    count = max(1, min(10, int(count or get_dynamic_config('JM_RECOMMEND_COUNT', globals().get('JM_RECOMMEND_COUNT', 5)) or 5)))
    items = fetch_ranking_recommendations(ranking=ranking, page=1, count=count, category=category)
    if not items:
        _send_jm_text(who, "暂时没有获取到 JM 推荐列表。")
        return
    message = _build_jm_recommend_message(items, items[0].get("ranking", "日榜"))
    _send_jm_text(who, message)


def _send_jm_tag_recommendation_now(who: str, tag: str, sort_by: str = "view", count: int = 3) -> None:
    category = get_dynamic_config('JM_RECOMMEND_CATEGORY', globals().get('JM_RECOMMEND_CATEGORY', 'all'))
    items = fetch_tag_recommendations(tag=tag, sort_by=sort_by, count=count, category=category)
    if not items:
        _send_jm_text(who, f"暂时没有找到 {tag} 相关的 JM 推荐。")
        return
    title = items[0].get("ranking", f"{tag}推荐")
    message = _build_jm_recommend_message(items, title)
    _send_jm_text(who, message)


def _format_compact_count(value) -> str:
    try:
        number = int(value or 0)
    except Exception:
        return ""
    if number >= 10000:
        return f"{number / 10000:.1f}w"
    return str(number) if number > 0 else ""


def _build_jm_title_search_message(query: str, items) -> str:
    lines = [f"JM title search: {query}"]
    for index, item in enumerate(items, start=1):
        extras = []
        tags = item.get("tags") or []
        if tags:
            extras.append("/".join(tags[:2]))
        if item.get("author"):
            extras.append(str(item.get("author"))[:18])
        views = _format_compact_count(item.get("views"))
        likes = _format_compact_count(item.get("likes"))
        if views:
            extras.append(f"v{views}")
        if likes:
            extras.append(f"like{likes}")
        if item.get("page_count"):
            extras.append(f"{item.get('page_count')}p")
        suffix = f" [{' | '.join(extras)}]" if extras else ""
        lines.append(f"{index}. JM{item.get('id')} {item.get('title')}{suffix}")
    lines.append("Send jm<ID> to download.")
    return "\n".join(lines)


def _send_jm_title_search_now(who: str, query: str, count: int = 5) -> None:
    category = get_dynamic_config('JM_RECOMMEND_CATEGORY', globals().get('JM_RECOMMEND_CATEGORY', 'all'))
    items = fetch_title_search_results(query=query, count=count, category=category)
    if not items:
        _send_jm_text(who, f"No JM title match: {query}")
        return
    _send_jm_text(who, _build_jm_title_search_message(query, items))


def _run_jm_download_task(album_id: str, who: str, sender: str) -> None:
    task_dir = None
    try:
        _jm_update_task(album_id, status="downloading", stage="start", message="任务已开始", started_at=_jm_task_now())
        work_root = os.path.join(root_dir, get_dynamic_config("JM_DOWNLOAD_DIR", globals().get("JM_DOWNLOAD_DIR", "downloads/jm")))
        max_pdf_mb = get_dynamic_config("JM_DOWNLOAD_MAX_PDF_MB", globals().get("JM_DOWNLOAD_MAX_PDF_MB", 100))
        image_threads = get_dynamic_config("JM_DOWNLOAD_IMAGE_THREADS", globals().get("JM_DOWNLOAD_IMAGE_THREADS", 8))
        photo_threads = get_dynamic_config("JM_DOWNLOAD_PHOTO_THREADS", globals().get("JM_DOWNLOAD_PHOTO_THREADS", 2))
        if get_dynamic_config('LOW_RESOURCE_MODE', globals().get('LOW_RESOURCE_MODE', False)):
            image_threads = min(int(image_threads), 2)
            photo_threads = min(int(photo_threads), 1)
        logger.info(f"开始 JM 下载任务: JM{album_id}, 发送者: {sender}, 聊天: {who}")
        _send_jm_text(who, f"开始下载 JM{album_id}，完成后会发 PDF。")
        pdf_path, task_dir = download_album_as_pdf(
            album_id,
            work_root,
            max_pdf_mb=max_pdf_mb,
            image_threads=image_threads,
            photo_threads=photo_threads,
            progress_callback=_jm_progress_callback(album_id),
        )
        _jm_update_task(album_id, status="sending", stage="sending", message="正在发送 PDF", pdf_path=pdf_path)
        if not _send_jm_pdf(who, pdf_path):
            raise JmDownloadError("PDF 已生成，但发送到微信失败")
        _jm_update_task(album_id, status="completed", stage="completed", message="已发送完成", finished_at=_jm_task_now(), pdf_path=pdf_path)
        logger.info(f"JM 下载并发送完成: JM{album_id}, PDF: {pdf_path}")
        time.sleep(2)
    except Exception as exc:
        logger.error(f"JM 下载任务失败: JM{album_id}, 错误: {exc}", exc_info=True)
        _jm_update_task(album_id, status="failed", stage="failed", message=str(exc)[:180], finished_at=_jm_task_now())
        _send_jm_text(who, f"JM{album_id} 失败：{str(exc)[:180]}")
    finally:
        with jm_download_active_lock:
            jm_download_active_ids.discard(album_id)
        if get_dynamic_config("JM_DOWNLOAD_DELETE_AFTER_SEND", globals().get("JM_DOWNLOAD_DELETE_AFTER_SEND", True)):
            cleanup_task_dir(task_dir)


def _handle_jm_download_if_any(raw_content: str, who: str, sender: str, is_group_chat: bool) -> bool:
    """在进入 AI 流程前拦截 JM 下载命令。"""
    if not get_dynamic_config('ENABLE_JM_DOWNLOAD', globals().get('ENABLE_JM_DOWNLOAD', False)):
        return False
    stripped_content = str(raw_content or "").strip()
    if stripped_content.startswith("/") and not re.match(r"^/jm\b|^/jm\s*|^/jm\d+", stripped_content, flags=re.IGNORECASE):
        return False

    status_args = _parse_jm_status_command(raw_content, is_group_chat)
    if status_args:
        if _jm_should_check_sender_permission(is_group_chat):
            if not (_is_admin_sender(sender) or _is_admin_sender(who)):
                _send_jm_text(who, "无权限查看 JM 下载队列。")
                return True
        _send_jm_text(who, _jm_format_status_message(status_args.get("album_id")))
        return True

    title_search_args = _parse_jm_title_search_command(raw_content, is_group_chat)
    if title_search_args:
        if _jm_should_check_sender_permission(is_group_chat):
            if not (_is_admin_sender(sender) or _is_admin_sender(who)):
                _send_jm_text(who, "No permission to use JM title search.")
                return True
        try:
            _send_jm_text(who, f"Searching JM title: {title_search_args.get('query')}")
            _send_jm_title_search_now(
                who,
                query=title_search_args.get("query"),
                count=title_search_args.get("count"),
            )
        except Exception as exc:
            logger.error(f"JM title search failed: {exc}", exc_info=True)
            _send_jm_text(who, f"JM title search failed: {str(exc)[:180]}")
        return True

    tag_recommend_args = _parse_jm_tag_recommend_command(raw_content, is_group_chat)
    if tag_recommend_args:
        if _jm_should_check_sender_permission(is_group_chat):
            if not (_is_admin_sender(sender) or _is_admin_sender(who)):
                _send_jm_text(who, "无权限使用 JM 标签推荐命令。")
                return True
        try:
            _send_jm_text(who, f"正在按标签搜索：{tag_recommend_args.get('tag')}")
            _send_jm_tag_recommendation_now(
                who,
                tag=tag_recommend_args.get("tag"),
                sort_by=tag_recommend_args.get("sort_by"),
                count=tag_recommend_args.get("count"),
            )
        except Exception as exc:
            logger.error(f"获取 JM 标签推荐失败: {exc}", exc_info=True)
            _send_jm_text(who, f"JM 标签推荐失败：{str(exc)[:180]}")
        return True

    recommend_args = _parse_jm_recommend_command(raw_content, is_group_chat)
    if recommend_args:
        if _jm_should_check_sender_permission(is_group_chat):
            if not (_is_admin_sender(sender) or _is_admin_sender(who)):
                _send_jm_text(who, "无权限使用 JM 推荐命令。")
                return True
        try:
            _send_jm_text(who, "正在获取 JM 推荐列表...")
            _send_jm_recommendation_now(
                who,
                ranking=recommend_args.get("ranking"),
                category=recommend_args.get("category"),
                count=recommend_args.get("count"),
            )
        except Exception as exc:
            logger.error(f"获取 JM 推荐列表失败: {exc}", exc_info=True)
            _send_jm_text(who, f"JM 推荐获取失败：{str(exc)[:180]}")
        return True

    if is_group_chat:
        album_id = _extract_jm_album_id_from_at_message(raw_content)
    else:
        match = re.match(
            r"^\s*/?jm\s*(\d{1,10})\s*$",
            str(raw_content or ""),
            flags=re.IGNORECASE,
        )
        album_id = match.group(1) if match else None

    if not album_id:
        return _handle_jm_natural_language_if_any(raw_content, who, sender, is_group_chat)

    if _jm_should_check_sender_permission(is_group_chat):
        if not (_is_admin_sender(sender) or _is_admin_sender(who)):
            _send_jm_text(who, "无权限使用 JM 下载命令。")
            return True

    logger.info(
        f"收到{'群聊' if is_group_chat else '私聊'} JM 下载命令: "
        f"JM{album_id}, 发送者: {sender}, 聊天: {who}"
    )

    with jm_download_active_lock:
        if album_id in jm_download_active_ids:
            _send_jm_text(who, _jm_format_status_message(album_id))
            return True
        _jm_cleanup_old_tasks_locked()
        jm_download_active_ids.add(album_id)
        jm_download_tasks[album_id] = {
            "album_id": album_id,
            "who": who,
            "sender": sender,
            "status": "queued",
            "stage": "queued",
            "message": "已加入下载队列",
            "requested_at": _jm_task_now(),
            "updated_at": _jm_task_now(),
        }

    try:
        jm_download_executor.submit(_run_jm_download_task, album_id, who, sender)
    except Exception as exc:
        with jm_download_active_lock:
            jm_download_active_ids.discard(album_id)
            task = jm_download_tasks.get(album_id)
            if task:
                task.update({
                    "status": "failed",
                    "stage": "submit_failed",
                    "message": str(exc)[:180],
                    "finished_at": _jm_task_now(),
                    "updated_at": _jm_task_now(),
                })
        logger.error(
            f"提交 JM 下载任务失败: JM{album_id}, 发送者: {sender}, 聊天: {who}, 错误: {exc}",
            exc_info=True,
        )
        _send_jm_text(who, f"JM{album_id} 任务提交失败。")
        return True

    logger.info(f"已提交 JM 下载任务: JM{album_id}, 发送者: {sender}, 聊天: {who}")
    _send_jm_text(who, _jm_format_status_message(album_id))
    return True


def _parse_jm_recommend_targets():
    raw_targets = get_dynamic_config('JM_RECOMMEND_TARGETS', globals().get('JM_RECOMMEND_TARGETS', ''))
    targets = []
    if isinstance(raw_targets, str):
        parts = re.split(r'[,\n，]+', raw_targets)
        targets = [part.strip() for part in parts if part.strip()]
    elif isinstance(raw_targets, (list, tuple, set)):
        targets = [str(item).strip() for item in raw_targets if str(item).strip()]
    if not targets:
        targets = _get_admin_nicknames()
    return [target for target in targets if target]


def _build_jm_recommend_message(items, ranking_name: str) -> str:
    lines = [f"JM{ranking_name}推荐"]
    for index, item in enumerate(items, start=1):
        tags = item.get("tags") or []
        tag_text = f" [{' / '.join(tags[:3])}]" if tags else ""
        lines.append(f"{index}. JM{item.get('id')} {item.get('title')}{tag_text}")
    lines.append("回复 jm编号 可下载。")
    return "\n".join(lines)


def jm_daily_recommendation_checker():
    last_sent_date = None
    while True:
        try:
            if not get_dynamic_config('ENABLE_JM_RECOMMENDATION', globals().get('ENABLE_JM_RECOMMENDATION', False)):
                time.sleep(60)
                continue
            if not get_dynamic_config('ENABLE_JM_DOWNLOAD', globals().get('ENABLE_JM_DOWNLOAD', False)):
                time.sleep(60)
                continue

            now = datetime.now()
            recommend_time = str(get_dynamic_config('JM_RECOMMEND_TIME', globals().get('JM_RECOMMEND_TIME', '09:30')) or '09:30').strip()
            if not re.match(r'^\d{2}:\d{2}$', recommend_time):
                logger.warning(f"JM每日推荐时间格式无效: {recommend_time}")
                time.sleep(300)
                continue

            today_key = now.strftime('%Y-%m-%d')
            if now.strftime('%H:%M') != recommend_time or last_sent_date == today_key:
                time.sleep(20)
                continue

            targets = _parse_jm_recommend_targets()
            if not targets:
                logger.warning("JM每日推荐已启用，但没有配置接收人或管理员账号。")
                last_sent_date = today_key
                time.sleep(60)
                continue

            ranking = get_dynamic_config('JM_RECOMMEND_RANKING', globals().get('JM_RECOMMEND_RANKING', 'day'))
            category = get_dynamic_config('JM_RECOMMEND_CATEGORY', globals().get('JM_RECOMMEND_CATEGORY', 'all'))
            count = max(1, min(10, int(get_dynamic_config('JM_RECOMMEND_COUNT', globals().get('JM_RECOMMEND_COUNT', 5)) or 5)))
            items = fetch_ranking_recommendations(ranking=ranking, page=1, count=count, category=category)
            if not items:
                logger.warning("JM每日推荐未获取到排行榜内容。")
                last_sent_date = today_key
                time.sleep(60)
                continue

            message = _build_jm_recommend_message(items, items[0].get("ranking", "日榜"))
            for target in targets:
                _wx_send_msg(target, message)
                logger.info(f"已发送JM每日推荐给 {target}")
                time.sleep(1)
            last_sent_date = today_key
        except Exception as exc:
            logger.error(f"JM每日推荐线程异常: {exc}", exc_info=True)
            time.sleep(300)
        else:
            time.sleep(60)

def _handle_admin_command_if_any(msg, who: str, sender: str, is_group_chat: bool) -> bool:
    """优先处理 /admin ... 指令。返回 True 表示已处理并终止后续逻辑。"""
    try:
        if msg is None:
            return False
        raw = (msg.content or "").strip()
        command_aliases = ('/添加用户', '/用户列表', '/help', '/帮助', '/管理员帮助')
        if not raw.startswith(ADMIN_CMD_PREFIX) and not raw.startswith(command_aliases):
            return False
        # 仅允许管理员执行
        if not (_is_admin_sender(sender) or _is_admin_sender(who)):
            _admin_send_message(who, "❌ 无权限执行管理员指令。请在 config.py 配置 BOT_ADMIN_NICKNAMES = ['你的昵称']。")
            return True

        if raw in ('/help', '/帮助', '/管理员帮助'):
            _admin_send_message(who, _admin_help_text())
            return True

        if raw.startswith('/添加用户'):
            arg_text = raw[len('/添加用户'):].strip()
            nickname, prompt_file = _parse_admin_add_user_args(arg_text)
            _admin_send_message(who, _admin_add_listen_user(nickname, prompt_file))
            return True

        if raw.startswith('/用户列表'):
            _admin_send_message(who, _admin_list_users())
            return True

        # 解析：/admin hot <text> | /admin hot_show | /admin hot_clear
        parts = raw.split(None, 2)
        if len(parts) < 2:
            _admin_send_message(who, _admin_help_text())
            return True
        sub = parts[1].strip().lower()

        # 目标 prompt 默认使用聊天窗口 who（群聊=群名，私聊=对话名）
        target_user_id = who

        if sub in ("help", "?", "帮助"):
            _admin_send_message(who, _admin_help_text())
            return True
        elif sub == "hot":
            if len(parts) < 3 or not parts[2].strip():
                _admin_send_message(who, "用法：/admin hot <要追加的规则文本>")
                return True
            rule = parts[2]
            # 防止把多行折叠：允许携带 \n
            rule = rule.replace("\\n", "\n")
            res = _append_hot_rule(target_user_id, rule)
            _admin_send_message(who, res)
            return True
        elif sub in ("hot_show", "hotshow"):
            snippet = _show_hot_rules(target_user_id)
            _admin_send_message(who, snippet)
            return True
        elif sub in ("hot_clear", "hotclear"):
            res = _clear_hot_rules(target_user_id)
            _admin_send_message(who, res)
            return True
        elif sub in ("add_user", "adduser", "add-listener"):
            if len(parts) < 3:
                _admin_send_message(who, "用法：/admin add_user 好友昵称 prompt名；昵称含空格时用：/admin add_user 好友昵称 | prompt名")
                return True
            nickname, prompt_file = _parse_admin_add_user_args(parts[2])
            _admin_send_message(who, _admin_add_listen_user(nickname, prompt_file))
            return True
        elif sub in ("list_users", "listusers", "users"):
            _admin_send_message(who, _admin_list_users())
            return True
        else:
            _admin_send_message(who, "未知子命令。\n" + _admin_help_text())
            return True
    except Exception as e:
        try:
            logger.error(f"处理 /admin 指令失败: {e}", exc_info=True)
        except Exception:
            pass
        return False


# 用户消息队列和聊天上下文管理
user_queues = {}  # {user_id: {'messages': [], 'last_message_time': 时间戳, ...}}
queue_lock = threading.Lock()  # 队列访问锁
recent_bot_sent_texts = {}
recent_bot_sent_texts_lock = threading.Lock()
chat_contexts = {}  # {user_id: [{'role': 'user', 'content': '...'}, ...]}
CHAT_CONTEXTS_FILE = "chat_contexts.json" # 存储聊天上下文的文件名
USER_TIMERS_FILE = "user_timers.json"  # 存储用户计时器状态的文件名

# 心跳相关全局变量
HEARTBEAT_INTERVAL = 5  # 秒
FLASK_SERVER_URL_BASE = f'http://localhost:{PORT}' # 使用从config导入的PORT

def _create_local_http_session(pool_size: int = 2):
    session = requests.Session()
    adapter = requests.adapters.HTTPAdapter(
        pool_connections=pool_size,
        pool_maxsize=pool_size,
        max_retries=0,
        pool_block=False,
    )
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session

def _is_local_socket_exhaustion_error(exc: Exception) -> bool:
    text = str(exc)
    return "[WinError 10048]" in text or "Only one usage of each socket address" in text or "每个套接字地址" in text

# --- REMINDER RELATED GLOBALS ---
RECURRING_REMINDERS_FILE = "recurring_reminders.json" # 存储重复和长期一次性提醒的文件名
# recurring_reminders 结构:
# [{'reminder_type': 'recurring', 'user_id': 'xxx', 'time_str': 'HH:MM', 'content': '...'},
#  {'reminder_type': 'one-off', 'user_id': 'xxx', 'target_datetime_str': 'YYYY-MM-DD HH:MM', 'content': '...'}]
recurring_reminders = [] # 内存中加载的提醒列表
recurring_reminder_lock = threading.RLock() # 锁，用于处理提醒文件和列表的读写

active_timers = {} # { (user_id, timer_id): Timer_object } (用于短期一次性提醒 < 10min)
timer_lock = threading.Lock()
next_timer_id = 0

class AsyncHTTPHandler(logging.Handler):
    def __init__(self, url, retry_attempts=3, timeout=3, max_queue_size=1000, batch_size=20, batch_timeout=5):
        """
        初始化异步 HTTP 日志处理器。

        Args:
            url (str): 发送日志的目标 URL。
            retry_attempts (int): 发送失败时的重试次数。
            timeout (int): HTTP 请求的超时时间（秒）。
            max_queue_size (int): 内存中日志队列的最大容量。
                                  当队列满时，新的日志消息将被丢弃。
            batch_size (int): 批量处理的日志数量，达到此数量会触发发送。
            batch_timeout (int): 批处理超时时间(秒)，即使未达到batch_size，
                               经过此时间也会发送当前累积的日志。
        """
        super().__init__()
        self.url = url
        self.retry_attempts = retry_attempts
        self.timeout = timeout
        self.log_queue = queue.Queue(maxsize=max_queue_size)
        self._stop_event = threading.Event()
        self.dropped_logs_count = 0  # 添加一个计数器来跟踪被丢弃的日志数量
        self.batch_size = batch_size  # 批处理大小
        self.batch_timeout = batch_timeout  # 批处理超时时间
        
        # 新增: 断路器相关属性
        self.consecutive_failures = 0  # 跟踪连续失败次数
        self.circuit_breaker_open = False  # 断路器状态
        self.circuit_breaker_reset_time = None  # 断路器重置时间
        self.CIRCUIT_BREAKER_THRESHOLD = 5  # 触发断路器的连续失败次数
        self.CIRCUIT_BREAKER_RESET_TIMEOUT = 60  # 断路器重置时间（秒）
        
        # 新增: HTTP请求统计
        self.total_requests = 0
        self.failed_requests = 0
        self.last_success_time = time.time()
        self.session_lock = threading.Lock()
        self.session = _create_local_http_session(pool_size=2)
        
        # 后台线程用于处理日志队列
        self.worker = threading.Thread(target=self._process_queue, daemon=True)
        self.worker.start()

    def _reset_session(self):
        with self.session_lock:
            try:
                self.session.close()
            except Exception:
                pass
            self.session = _create_local_http_session(pool_size=2)

    def emit(self, record):
        """
        格式化日志记录并尝试将其放入队列。
        如果队列已满，则放弃该日志并记录警告。
        """
        try:
            log_entry = self.format(record)
            # 使用非阻塞方式放入队列
            self.log_queue.put(log_entry, block=False)
        except queue.Full:
            # 当队列满时，捕获 queue.Full 异常
            self.dropped_logs_count += 1
            # 避免在日志处理器内部再次调用 logger (可能导致死循环)
            # 每丢弃一定数量的日志后才记录一次，避免刷屏
            if self.dropped_logs_count % 100 == 1:  # 每丢弃100条日志记录一次（第1, 101, 201...条时记录）
                logging.warning(f"日志队列已满 (容量 {self.log_queue.maxsize})，已丢弃 {self.dropped_logs_count} 条日志。请检查日志接收端或网络。")
        except Exception:
            # 处理其他可能的格式化或放入队列前的错误
            self.handleError(record)

    def _should_attempt_send(self):
        """检查断路器是否开启，决定是否尝试发送"""
        if not self.circuit_breaker_open:
            return True
        
        now = time.time()
        if self.circuit_breaker_reset_time and now >= self.circuit_breaker_reset_time:
            # 重置断路器
            logging.info("日志发送断路器重置，恢复尝试发送")
            self.circuit_breaker_open = False
            self.consecutive_failures = 0
            return True
        
        return False

    def _process_queue(self):
        """
        后台工作线程，积累一定数量的日志后批量发送到目标 URL。
        """
        headers = {
            'Content-Type': 'application/json',
            'User-Agent': 'WeChatBot/1.0'
        }
        batch = []  # 用于存储批处理日志
        last_batch_time = time.time()  # 上次发送批处理的时间
        
        while not self._stop_event.is_set():
            try:
                # 等待日志消息，设置超时以便能响应停止事件和批处理超时
                try:
                    # 使用较短的超时时间以便及时检查批处理超时
                    log_entry = self.log_queue.get(timeout=0.5)
                    batch.append(log_entry)
                    # 标记队列任务完成
                    self.log_queue.task_done()
                except queue.Empty:
                    # 队列为空时，检查是否应该发送当前批次（超时）
                    pass
                
                current_time = time.time()
                batch_timeout_reached = current_time - last_batch_time >= self.batch_timeout
                batch_size_reached = len(batch) >= self.batch_size
                
                # 如果达到批量大小或超时，且有日志要发送
                if (batch_size_reached or batch_timeout_reached) and batch:
                    # 新增: 检查断路器状态
                    if self._should_attempt_send():
                        success = self._send_batch(batch, headers)
                        if success:
                            self.consecutive_failures = 0  # 重置失败计数
                            self.last_success_time = time.time()
                        else:
                            self.consecutive_failures += 1
                            self.failed_requests += 1
                            if self.consecutive_failures >= self.CIRCUIT_BREAKER_THRESHOLD:
                                # 打开断路器
                                self.circuit_breaker_open = True
                                self.circuit_breaker_reset_time = time.time() + self.CIRCUIT_BREAKER_RESET_TIMEOUT
                                logging.warning(f"日志发送连续失败 {self.consecutive_failures} 次，断路器开启 {self.CIRCUIT_BREAKER_RESET_TIMEOUT} 秒")
                    else:
                        # 断路器开启，暂时不发送
                        reset_remaining = self.circuit_breaker_reset_time - time.time() if self.circuit_breaker_reset_time else 0
                        logging.debug(f"断路器开启状态，暂不发送 {len(batch)} 条日志，将在 {reset_remaining:.1f} 秒后尝试恢复")
                    
                    batch = []  # 无论是否发送成功，都清空批次
                    last_batch_time = current_time  # 重置批处理时间
            
            except Exception as e:
                # 出错时清空当前批次，避免卡住
                logging.error(f"日志处理队列异常: {str(e)}", exc_info=True)
                batch = []
                last_batch_time = time.time()
                time.sleep(1)  # 出错后暂停一下，避免CPU占用过高
        
        # 关闭前发送剩余的日志
        if batch:
            self._send_batch(batch, headers)

    def _send_batch(self, batch, headers):
        """
        发送一批日志记录，使用改进的重试策略
        
        返回:
            bool: 是否成功发送
        """
        data = {'logs': batch}
        
        # 改进1: 使用固定的最大重试延迟上限
        MAX_RETRY_DELAY = 2.0  # 最大重试延迟（秒）
        BASE_DELAY = 0.5       # 基础延迟（秒）
        
        self.total_requests += 1
        
        for attempt in range(self.retry_attempts):
            try:
                with self.session_lock:
                    resp = self.session.post(
                        self.url,
                        json=data,
                        headers=headers,
                        timeout=self.timeout
                    )
                resp.raise_for_status()  # 检查 HTTP 错误状态码
                # 成功发送，记录日志数量
                if attempt > 0:
                    logging.info(f"在第 {attempt+1} 次尝试后成功发送 {len(batch)} 条日志")
                else:
                    logging.debug(f"成功批量发送 {len(batch)} 条日志")
                return True  # 成功返回
            except requests.exceptions.RequestException as e:
                # 改进2: 根据错误类型区分处理
                if isinstance(e, requests.exceptions.Timeout):
                    logging.warning(f"日志发送超时 (尝试 {attempt+1}/{self.retry_attempts})")
                    delay = min(BASE_DELAY, MAX_RETRY_DELAY)  # 对超时使用较短的固定延迟
                elif isinstance(e, requests.exceptions.ConnectionError):
                    if _is_local_socket_exhaustion_error(e):
                        logging.warning(f"日志发送连接错误：本机端口暂时耗尽/复用失败 (尝试 {attempt+1}/{self.retry_attempts})")
                    else:
                        logging.warning(f"日志发送连接错误 (尝试 {attempt+1}/{self.retry_attempts}): {e}")
                    self._reset_session()
                    delay = min(BASE_DELAY * (1.5 ** attempt), MAX_RETRY_DELAY)  # 有限的指数退避
                else:
                    logging.warning(f"日志发送失败 (尝试 {attempt+1}/{self.retry_attempts}): {e}")
                    delay = min(BASE_DELAY * (1.5 ** attempt), MAX_RETRY_DELAY)  # 有限的指数退避
                
                # 最后一次尝试不需要等待
                if attempt < self.retry_attempts - 1:
                    time.sleep(delay)
        
        # 改进3: 所有重试都失败，记录警告并返回失败状态
        downtime = time.time() - self.last_success_time
        logging.error(f"发送日志批次失败，已达到最大重试次数 ({self.retry_attempts})，丢弃 {len(batch)} 条日志 (连续失败: {self.consecutive_failures+1}, 持续时间: {downtime:.1f}秒)")
        return False  # 返回失败状态
    
    def get_stats(self):
        """返回日志处理器的统计信息"""
        return {
            'queue_size': self.log_queue.qsize(),
            'queue_capacity': self.log_queue.maxsize,
            'dropped_logs': self.dropped_logs_count,
            'total_requests': self.total_requests,
            'failed_requests': self.failed_requests,
            'circuit_breaker_status': 'open' if self.circuit_breaker_open else 'closed',
            'consecutive_failures': self.consecutive_failures
        }

    def close(self):
        """
        停止工作线程并等待队列处理完成（或超时）。
        """
        if not self.log_queue.empty():
            logging.info(f"关闭日志处理器，还有 {self.log_queue.qsize()} 条日志待处理")
            try:
                # 尝试最多等待30秒处理剩余日志
                self.log_queue.join(timeout=30)
            except:
                pass
        
        self._stop_event.set()
        self.worker.join(timeout=self.timeout * self.retry_attempts + 5)  # 等待一个合理的时间
        
        if self.worker.is_alive():
            logging.warning("日志处理线程未能正常退出")
        else:
            logging.info("日志处理线程已正常退出")
        try:
            self.session.close()
        except Exception:
            pass
        
        super().close()

# 创建日志格式器
formatter = logging.Formatter('%(asctime)s - %(levelname)s - %(message)s')

# 初始化异步HTTP处理器
async_http_handler = AsyncHTTPHandler(
    url=f'http://localhost:{PORT}/api/log',
    batch_size=30,  # 一次发送30条日志，减少本机HTTP连接压力
    batch_timeout=3  # 即使不满30条，最多等待3秒也发送
)
async_http_handler.setFormatter(formatter)

# 配置根Logger
logger = logging.getLogger()
logger.setLevel(logging.INFO)
logger.handlers.clear()

# 添加异步HTTP日志处理器
logger.addHandler(async_http_handler)

# 同时可以保留控制台日志处理器
console_handler = logging.StreamHandler()
console_handler.setFormatter(formatter)
logger.addHandler(console_handler)

# 获取微信窗口对象
try:
    logger.info("\033[32m正在初始化微信接口...\033[0m")
    wx = WeChat()
    logger.info("\033[32m微信接口初始化成功！\033[0m")
except Exception as e:
    logger.error("\033[31m━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\033[0m")
    logger.error("\033[31m初始化微信接口失败！\033[0m")
    logger.error(f"\033[31m错误: {e}\033[0m")
    logger.error("\033[31m━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\033[0m")
    logger.error("")
    logger.error("\033[33m📋 解决方案：\033[0m")
    logger.error("")
    logger.error("\033[36m方案1: 重启微信\033[0m")
    logger.error("\033[90m   → 适用场景: 出现'NoneType'或'窗口未找到'错误\033[0m")
    logger.error("\033[90m   → 操作步骤: 完全退出微信 → 重新打开 → 登录后再运行\033[0m")
    logger.error("")
    logger.error("\033[36m方案2: 重启Run.bat\033[0m")
    logger.error("\033[90m   → 适用场景: 刚导入配置，出现404错误\033[0m")
    logger.error("\033[90m   → 操作步骤: 关闭当前窗口 → 重新运行Run.bat\033[0m")
    logger.error("")
    logger.error("\033[36m方案3: 检查微信版本\033[0m")
    logger.error("\033[90m   → 适用场景: 上述方法无效，可能版本不兼容\033[0m")
    logger.error("\033[90m   → 要求版本: 微信4.1.2\033[0m")
    logger.error("请确认已安装并登录受支持的 Windows 微信客户端。")
    logger.error("")
    logger.error("\033[31m━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\033[0m")
    exit(1)
# 获取登录用户的名字
ROBOT_WX_NAME = wx.nickname

# 存储用户的计时器和随机等待时间
user_timers = {}
user_wait_times = {}
emoji_timer = None
emoji_timer_lock = threading.Lock()
# 全局变量，控制消息发送状态
can_send_messages = True
is_sending_message = False

# 用于拍一拍功能的全局变量
user_last_msg = {}  # {user_id: msg对象} 存储每个用户最后发送的消息对象
bot_last_sent_msg = {}  # {user_id: wx.GetLastMessage()} 存储机器人发送给每个用户的最后一条消息

# 仓库内置控制层通过 Windows UIAutomation 操作微信，所有窗口操作必须串行执行。
wx_operation_lock = threading.RLock()


def _wx_send_msg(who: str, text: str):
    _record_bot_sent_text(who, text)
    with wx_operation_lock:
        return wx.SendMsg(msg=text, who=who)


def _wx_send_file(who: str, filepath: str):
    with wx_operation_lock:
        return wx.SendFiles(filepath=filepath, who=who)


def _wx_add_listener(nickname: str):
    with wx_operation_lock:
        return wx.AddListenChat(nickname=nickname, callback=message_listener)


notification_worker_stop_event = threading.Event()


def _notification_gateway_enabled() -> bool:
    return bool(get_dynamic_config(
        'ENABLE_LOCAL_NOTIFICATION_GATEWAY',
        globals().get('ENABLE_LOCAL_NOTIFICATION_GATEWAY', True),
    ))


def _notification_db_path() -> str:
    configured = str(get_dynamic_config(
        'LOCAL_NOTIFICATION_DB_PATH',
        globals().get('LOCAL_NOTIFICATION_DB_PATH', 'data/local_notifications.db'),
    ) or 'data/local_notifications.db')
    if not os.path.isabs(configured):
        configured = os.path.join(root_dir, configured)
    return configured


def local_notification_worker() -> None:
    """Send queued localhost notifications through the shared WeChat lock."""
    recovered = False
    while not notification_worker_stop_event.is_set():
        if not _notification_gateway_enabled():
            notification_worker_stop_event.wait(2.0)
            continue
        db_path = _notification_db_path()
        job = None
        try:
            if not recovered:
                recovered_count = notification_db.recover_stale_claims(db_path)
                if recovered_count:
                    logger.warning("已恢复 %s 条中断的本地通知任务。", recovered_count)
                recovered = True
            job = notification_db.claim_due_notification(db_path)
            if job is None:
                poll_seconds = max(0.5, float(get_dynamic_config(
                    'LOCAL_NOTIFICATION_POLL_SECONDS',
                    globals().get('LOCAL_NOTIFICATION_POLL_SECONDS', 2),
                ) or 2))
                notification_worker_stop_event.wait(poll_seconds)
                continue
            result = _wx_send_msg(job['target'], job['message'])
            if result is False:
                raise RuntimeError("WeChat controller returned False")
            notification_db.mark_sent(db_path, job['id'])
            logger.info("本地通知已发送: id=%s, target=%s", job['id'], job['target'])
        except Exception as exc:
            if job:
                retry_base = int(get_dynamic_config(
                    'LOCAL_NOTIFICATION_RETRY_BASE_SECONDS',
                    globals().get('LOCAL_NOTIFICATION_RETRY_BASE_SECONDS', 5),
                ) or 5)
                notification_db.mark_failed(db_path, job['id'], exc, retry_base_seconds=retry_base)
                logger.error("本地通知发送失败: id=%s, error=%s", job['id'], exc)
                job = None
            else:
                logger.error("本地通知队列处理失败: %s", exc, exc_info=True)
                notification_worker_stop_event.wait(3.0)


def _record_bot_sent_text(who: str, text: str) -> None:
    normalized = _normalize_bot_echo_text(text)
    if not normalized:
        return
    now = time.time()
    with recent_bot_sent_texts_lock:
        entries = recent_bot_sent_texts.setdefault(who, deque(maxlen=30))
        entries.append((normalized, now))


def _normalize_bot_echo_text(text: str) -> str:
    normalized = str(text or "")
    normalized = normalized.replace("\u2005", " ").replace("\u200b", "")
    normalized = re.sub(r"\s+", " ", normalized).strip()
    return normalized


def _compact_bot_echo_text(text: str) -> str:
    normalized = _normalize_bot_echo_text(text)
    return re.sub(r"\s+", "", normalized)


def _bot_echo_texts_match(expected: str, actual: str) -> bool:
    expected = _normalize_bot_echo_text(expected)
    actual = _normalize_bot_echo_text(actual)
    if not expected or not actual:
        return False
    if expected == actual:
        return True
    compact_expected = _compact_bot_echo_text(expected)
    compact_actual = _compact_bot_echo_text(actual)
    if compact_expected == compact_actual:
        return True
    expected_fingerprint = re.sub(r'[^0-9a-z\u4e00-\u9fff]+', '', compact_expected.lower())
    actual_fingerprint = re.sub(r'[^0-9a-z\u4e00-\u9fff]+', '', compact_actual.lower())
    if not expected_fingerprint or not actual_fingerprint:
        return False
    shorter, longer = sorted((expected_fingerprint, actual_fingerprint), key=len)
    allowed_wrapper = max(24, int(len(shorter) * 0.12))
    return (
        len(shorter) >= 24
        and shorter in longer
        and len(longer) - len(shorter) <= allowed_wrapper
    )


def _is_recent_bot_sent_text(who: str, text: str, max_age_seconds: float = 600.0) -> bool:
    normalized = _normalize_bot_echo_text(text)
    if not normalized:
        return False
    now = time.time()
    with recent_bot_sent_texts_lock:
        entries = recent_bot_sent_texts.get(who)
        if not entries:
            return False
        while entries and now - entries[0][1] > max_age_seconds:
            entries.popleft()
        for sent_text, _ in entries:
            if _bot_echo_texts_match(sent_text, normalized):
                return True
    return False


def _filter_recent_bot_echo_messages(who: str, messages):
    kept = []
    for message in messages or []:
        if _is_recent_bot_sent_text(who, message):
            logger.warning(
                "合并队列前移除机器人近期回复回显。用户=%s，内容=%r",
                who,
                _normalize_bot_echo_text(message)[:120],
            )
            continue
        kept.append(message)
    return kept


def _sanitize_chat_context_history(context_list):
    """Remove delayed bot echoes and replies generated from those echoes."""
    cleaned = []
    known_assistant_texts = []
    removed_count = 0
    drop_assistant_run = False
    timestamp_splitter = re.compile(
        r'(?=\[\d{4}-\d{2}-\d{2}\s+[^\]]*?\d{2}:\d{2}:\d{2}\]\s*)'
    )

    for item in context_list or []:
        role = str(item.get('role') or '')
        content = str(item.get('content') or '')
        if role == 'assistant':
            normalized = _normalize_bot_echo_text(content)
            if normalized:
                known_assistant_texts.append(normalized)
                known_assistant_texts = known_assistant_texts[-30:]
            if drop_assistant_run:
                removed_count += 1
                continue
            cleaned.append(item)
            continue

        if role != 'user':
            drop_assistant_run = False
            cleaned.append(item)
            continue

        drop_assistant_run = False
        parts = [part for part in timestamp_splitter.split(content) if part.strip()]
        if not parts:
            parts = [content]
        kept_parts = []
        had_echo = False
        for part in parts:
            normalized_part = _normalize_bot_echo_text(part)
            if normalized_part and any(
                _bot_echo_texts_match(previous, normalized_part)
                for previous in known_assistant_texts
            ):
                had_echo = True
                removed_count += 1
                continue
            kept_parts.append(part.strip())

        if had_echo:
            drop_assistant_run = True
        clean_content = ' '.join(part for part in kept_parts if part).strip()
        if clean_content:
            cleaned.append({'role': 'user', 'content': clean_content})

    return cleaned, removed_count


def _is_self_stamped_message(sender: str, msgattr: str) -> bool:
    normalized_sender = str(sender or "").strip()
    return (
        normalized_sender == str(ROBOT_WX_NAME).strip()
        or normalized_sender.lower() in ("self", "me")
        or msgattr == "self"
    )


def _is_base_url_untrusted(base_url: str) -> bool:
    return False

# 初始化OpenAI客户端
client = OpenAI(
    api_key=DEEPSEEK_API_KEY,
    base_url=DEEPSEEK_BASE_URL
)

#初始化在线 AI 客户端 (如果启用)
online_client: Optional[OpenAI] = None
if ENABLE_ONLINE_API:
    try:
        online_client = OpenAI(
            api_key=_resolve_api_key(ONLINE_API_KEY, "OPENAI_API_KEY", "ONLINE_API_KEY"),
            base_url=ONLINE_BASE_URL
        )
        logger.info("联网搜索 API 客户端已初始化。")
    except Exception as e:
        logger.error(f"初始化联网搜索 API 客户端失败: {e}", exc_info=True)
        ENABLE_ONLINE_API = False # 初始化失败则禁用该功能
        logger.warning("由于初始化失败，联网搜索功能已被禁用。")

# 初始化辅助模型客户端 (如果启用)
assistant_client: Optional[OpenAI] = None
if ENABLE_ASSISTANT_MODEL:
    try:
        assistant_client = OpenAI(
            api_key=ASSISTANT_API_KEY,
            base_url=ASSISTANT_BASE_URL
        )
        logger.info("辅助模型 API 客户端已初始化。")
    except Exception as e:
        logger.error(f"初始化辅助模型 API 客户端失败: {e}", exc_info=True)
        ENABLE_ASSISTANT_MODEL = False # 初始化失败则禁用该功能
        logger.warning("由于初始化失败，辅助模型功能已被禁用。")

def get_chat_type_info(user_name):
    """
    获取指定用户的聊天窗口类型信息（群聊或私聊）
    
    Args:
        user_name (str): 用户昵称
        
    Returns:
        bool: True表示群聊，False表示私聊，None表示未找到或出错
    """
    try:
        # 获取所有聊天窗口
        with wx_operation_lock:
            chats = wx.GetAllSubWindow()
        for chat in chats:
            chat_info = chat.ChatInfo()
            # 获取聊天窗口的名称/标识符
            chat_who = getattr(chat, 'who', None) or chat_info.get('who', None)
            
            # 只处理匹配的聊天窗口
            if chat_who == user_name:
                chat_type = chat_info.get('chat_type')
                is_group = (chat_type == 'group')
                logger.info(f"找到用户 '{user_name}' 的聊天类型: {chat_type} ({'群聊' if is_group else '私聊'})")
                return is_group
        
        logger.warning(f"未找到用户 '{user_name}' 的聊天窗口信息")
        return None
        
    except Exception as e:
        logger.error(f"获取用户 '{user_name}' 聊天类型时出错: {e}")
        return None

def update_group_chat_cache():
    """
    更新群聊缓存信息
    """
    global group_chat_cache
    
    try:
        with group_cache_lock:
            logger.info("开始更新群聊类型缓存...")
            for user_name in user_names:
                chat_type_result = get_chat_type_info(user_name)
                if chat_type_result is not None:
                    group_chat_cache[user_name] = chat_type_result
                    logger.info(f"缓存用户 '{user_name}': {'群聊' if chat_type_result else '私聊'}")
                else:
                    logger.warning(f"无法确定用户 '{user_name}' 的聊天类型，将默认处理为私聊")
                    group_chat_cache[user_name] = False
            
            logger.info(f"群聊类型缓存更新完成，共缓存 {len(group_chat_cache)} 个用户信息")
            
    except Exception as e:
        logger.error(f"更新群聊缓存时出错: {e}")

def is_user_group_chat(user_name):
    """
    检查指定用户是否为群聊
    
    Args:
        user_name (str): 用户昵称
        
    Returns:
        bool: True表示群聊，False表示私聊
    """
    with group_cache_lock:
        # 如果缓存中没有该用户信息，则实时获取
        if user_name not in group_chat_cache:
            chat_type_result = get_chat_type_info(user_name)
            if chat_type_result is not None:
                group_chat_cache[user_name] = chat_type_result
            else:
                # 如果无法获取，默认为私聊
                group_chat_cache[user_name] = False
        
        return group_chat_cache.get(user_name, False)

def parse_time(time_str):
    try:
        TimeResult = datetime.strptime(time_str, "%H:%M").time()
        return TimeResult
    except Exception as e:
        logger.error("\033[31m错误：主动消息安静时间设置有误！请填00:00-23:59 不要填24:00,并请注意中间的符号为英文冒号！\033[0m")

quiet_time_start = parse_time(QUIET_TIME_START)
quiet_time_end = parse_time(QUIET_TIME_END)

def check_user_timeouts():
    """
    检查用户是否超时未活动，并将主动消息加入队列以触发联网检查流程。
    线程持续运行，根据动态配置决定是否执行主动消息逻辑。
    """
while True:
        try:
            # 动态检查配置，如果关闭则跳过但不退出线程
            if not get_dynamic_config('ENABLE_AUTO_MESSAGE', ENABLE_AUTO_MESSAGE):
                time.sleep(5)  # 配置关闭时短暂休眠，以便快速响应配置变更
                continue
                
            current_epoch_time = time.time()

            for user in user_names:
                last_active = user_timers.get(user)
                wait_time = user_wait_times.get(user)

                if isinstance(last_active, (int, float)) and isinstance(wait_time, (int, float)):
                    if current_epoch_time - last_active >= wait_time and not is_quiet_time():
                        # 检查是否启用了忽略群聊主动消息的配置
                        if IGNORE_GROUP_CHAT_FOR_AUTO_MESSAGE and is_user_group_chat(user):
                            logger.info(f"用户 {user} 是群聊且配置为忽略群聊主动消息，跳过发送主动消息")
                            # 重置计时器以避免频繁检查
                            reset_user_timer(user)
                            continue
                        
                        # 构造主动消息（模拟用户消息格式）
                        formatted_now = datetime.now().strftime("%Y-%m-%d %A %H:%M:%S")
                        auto_content = f"触发主动发消息：[{formatted_now}] {AUTO_MESSAGE}"
                        logger.info(f"为用户 {user} 生成主动消息并加入队列: {auto_content}")

                        # 将主动消息加入队列（模拟用户消息）
                        with queue_lock:
                            if user not in user_queues:
                                user_queues[user] = {
                                    'messages': [auto_content],
                                    'sender_name': user,
                                    'username': user,
                                    'last_message_time': time.time()
                                }
                            else:
                                user_queues[user]['messages'].append(auto_content)
                                user_queues[user]['last_message_time'] = time.time()
                        # 重置计时器（不触发 on_user_message）
                        reset_user_timer(user)
                        
            time.sleep(10)  # 正常工作时的检查间隔
            
        except Exception as e:
            logger.error(f"主动消息检查线程异常: {e}", exc_info=True)
            time.sleep(10)  # 异常时也要休眠避免忙等

def reset_user_timer(user):
    user_timers[user] = time.time()
    user_wait_times[user] = get_random_wait_time()

def get_random_wait_time():
    return random.uniform(MIN_COUNTDOWN_HOURS, MAX_COUNTDOWN_HOURS) * 3600  # 转换为秒

# 当接收到用户的新消息时，调用此函数
def on_user_message(user):
    if user not in user_names:
        user_names.append(user)
    reset_user_timer(user)


# 修改get_user_prompt函数
def get_user_prompt(user_id):
    # 查找映射中的文件名，若不存在则使用user_id
    prompt_file = prompt_mapping.get(user_id, user_id)
    prompt_path = os.path.join(root_dir, 'prompts', f'{prompt_file}.md')
    
    if not os.path.exists(prompt_path):
        logger.error(f"Prompt文件不存在: {prompt_path}")
        raise FileNotFoundError(f"Prompt文件 {prompt_file}.md 未找到于 prompts 目录")

    # 增强编码处理的文件读取
    prompt_content = None
    try:
        with open(prompt_path, 'r', encoding='utf-8') as file:
            prompt_content = file.read()
    except UnicodeDecodeError as e:
        logger.warning(f"UTF-8解码失败，尝试其他编码格式: {prompt_path}, 错误: {e}")
        # 尝试常见的编码格式
        for encoding in ['gbk', 'gb2312', 'latin-1', 'cp1252']:
            try:
                with open(prompt_path, 'r', encoding=encoding) as file:
                    prompt_content = file.read()
                logger.info(f"成功使用 {encoding} 编码读取Prompt文件: {prompt_path}")
                # 重新以UTF-8编码保存文件
                backup_path = f"{prompt_path}.bak_{int(time.time())}"
                try:
                    shutil.copy(prompt_path, backup_path)
                    with open(prompt_path, 'w', encoding='utf-8') as file:
                        file.write(prompt_content)
                    logger.info(f"已将Prompt文件重新转换为UTF-8编码: {prompt_path} (备份: {backup_path})")
                except Exception as save_err:
                    logger.error(f"重新保存Prompt文件失败: {save_err}")
                break
            except (UnicodeDecodeError, Exception):
                continue
        else:
            # 所有编码都失败
            backup_path = f"{prompt_path}.corrupted_{int(time.time())}"
            try:
                shutil.copy(prompt_path, backup_path)
                logger.error(f"无法解码Prompt文件，已备份到: {backup_path}")
            except Exception as backup_err:
                logger.error(f"备份损坏Prompt文件失败: {backup_err}")
            raise UnicodeDecodeError(f"无法解码Prompt文件: {prompt_path}", b'', 0, 1, "所有编码格式都失败")
    
    if prompt_content is None:
        raise FileNotFoundError(f"无法读取Prompt文件内容: {prompt_path}")
    
    # 处理记忆的上传
    if not get_dynamic_config('UPLOAD_MEMORY_TO_AI', UPLOAD_MEMORY_TO_AI):
        # 如果不上传记忆到AI，则移除所有记忆片段
        memory_marker = "## 记忆片段"
        if memory_marker in prompt_content:
            prompt_content = prompt_content.split(memory_marker, 1)[0].strip()
        return prompt_content
    
    # 上传记忆到AI时，需要合并prompt文件中的记忆和JSON文件中的记忆
    json_memories = load_core_memory_from_json(user_id)
    json_memory_content = format_json_memories_for_prompt(json_memories)
    
    # 如果有JSON记忆需要添加
    if json_memory_content:
        # 找到prompt内容的结尾，添加JSON记忆
        if prompt_content.endswith('\n'):
            combined_content = prompt_content + '\n' + json_memory_content
        else:
            combined_content = prompt_content + '\n\n' + json_memory_content
        
        logger.debug(f"为用户 {user_id} 合并了 {len(json_memories)} 条JSON记忆到prompt中")
        return combined_content
    else:
        # 没有JSON记忆，直接返回原始prompt内容
        return prompt_content
             
# 加载聊天上下文
def load_chat_contexts():
    """从文件加载聊天上下文。"""
    global chat_contexts # 声明我们要修改全局变量
    try:
        if os.path.exists(CHAT_CONTEXTS_FILE):
            with open(CHAT_CONTEXTS_FILE, 'r', encoding='utf-8') as f:
                loaded_contexts = json.load(f)
                if isinstance(loaded_contexts, dict):
                    removed_echoes = 0
                    for user_id, history in list(loaded_contexts.items()):
                        if not isinstance(history, list):
                            continue
                        sanitized, removed = _sanitize_chat_context_history(history)
                        loaded_contexts[user_id] = sanitized
                        removed_echoes += removed
                    chat_contexts = loaded_contexts
                    logger.info(f"成功从 {CHAT_CONTEXTS_FILE} 加载 {len(chat_contexts)} 个用户的聊天上下文。")
                    if removed_echoes:
                        logger.warning(
                            "加载聊天上下文时清理了 %s 条机器人回显或其衍生回复。",
                            removed_echoes,
                        )
                        save_chat_contexts()
                else:
                    logger.warning(f"{CHAT_CONTEXTS_FILE} 文件内容格式不正确（非字典），将使用空上下文。")
                    chat_contexts = {} # 重置为空
        else:
            logger.info(f"{CHAT_CONTEXTS_FILE} 未找到，将使用空聊天上下文启动。")
            chat_contexts = {} # 初始化为空
    except json.JSONDecodeError:
        logger.error(f"解析 {CHAT_CONTEXTS_FILE} 失败，文件可能已损坏。将使用空上下文。")
        # 可以考虑在这里备份损坏的文件
        # shutil.copy(CHAT_CONTEXTS_FILE, CHAT_CONTEXTS_FILE + ".corrupted")
        chat_contexts = {} # 重置为空
    except Exception as e:
        logger.error(f"加载聊天上下文失败: {e}", exc_info=True)
        chat_contexts = {} # 出现其他错误也重置为空，保证程序能启动

def merge_context(context_list):
    """
    合并连续相同 role 的消息，保证 user/assistant 交替。
    """
    if not context_list:
        return []
    merged = []
    last_role = None
    buffer = []
    for item in context_list:
        role = item.get('role')
        content = item.get('content', '')
        if role == last_role:
            buffer.append(content)
        else:
            if buffer:
                merged.append({'role': last_role, 'content': '\n'.join(buffer)})
            buffer = [content]
            last_role = role
    if buffer:
        merged.append({'role': last_role, 'content': '\n'.join(buffer)})
    return merged

# 保存聊天上下文
def save_chat_contexts():
    """将当前聊天上下文保存到文件。"""
    global chat_contexts
    temp_file_path = CHAT_CONTEXTS_FILE + ".tmp"
    try:
        # 创建要保存的上下文副本，以防在写入时被其他线程修改
        # 如果在 queue_lock 保护下调用，则直接使用全局 chat_contexts 即可
        contexts_to_save = dict(chat_contexts) # 创建浅拷贝
        # --- 新增：保存前合并每个用户的上下文 ---
        for user in contexts_to_save:
            contexts_to_save[user] = merge_context(contexts_to_save[user])
        # --- END ---
        with open(temp_file_path, 'w', encoding='utf-8') as f:
            json.dump(contexts_to_save, f, ensure_ascii=False, indent=4)
        shutil.move(temp_file_path, CHAT_CONTEXTS_FILE) # 原子替换
        logger.debug(f"聊天上下文已成功保存到 {CHAT_CONTEXTS_FILE}")
    except Exception as e:
        logger.error(f"保存聊天上下文到 {CHAT_CONTEXTS_FILE} 失败: {e}", exc_info=True)
        if os.path.exists(temp_file_path):
            try:
                os.remove(temp_file_path) # 清理临时文件
            except OSError:
                pass # 忽略清理错误

def get_deepseek_response(message, user_id, store_context=True, is_summary=False, context_user_message=None):
    """
    从 DeepSeek API 获取响应，确保正确的上下文处理，并持久化上下文。

    参数:
        message (str): 用户的消息或系统提示词（用于工具调用）。
        user_id (str): 用户或系统组件的标识符。
        store_context (bool): 是否将此交互存储到聊天上下文中。
                              对于工具调用（如解析或总结），设置为 False。
        context_user_message (str): 可选。API 使用增强提示时，聊天历史里保存的用户原话。
    """
    try:
        # 每次调用都重新加载聊天上下文，以应对文件被外部修改的情况
        load_chat_contexts()
        
        logger.info(f"调用 Chat API - ID: {user_id}, 是否存储上下文: {store_context}, 消息: {message[:100]}...") # 日志记录消息片段

        messages_to_send = []
        context_limit = MAX_GROUPS * 2  # 最大消息总数（不包括系统消息）

        if store_context:
            # --- 处理需要上下文的常规聊天消息 ---
            # 1. 获取该用户的系统提示词
            try:
                user_prompt = get_user_prompt(user_id)
                reply_length_instruction = build_reply_length_instruction()
                if reply_length_instruction:
                    user_prompt = user_prompt.rstrip() + "\n\n" + reply_length_instruction
                messages_to_send.append({"role": "system", "content": user_prompt})
            except FileNotFoundError as e:
                logger.error(f"用户 {user_id} 的提示文件错误: {e}，使用默认提示。")
                fallback_prompt = "你是一个乐于助人的助手。"
                reply_length_instruction = build_reply_length_instruction()
                if reply_length_instruction:
                    fallback_prompt += "\n\n" + reply_length_instruction
                messages_to_send.append({"role": "system", "content": fallback_prompt})

            # 2. 管理并检索聊天历史记录
            with queue_lock: # 确保对 chat_contexts 的访问是线程安全的
                if user_id not in chat_contexts:
                    chat_contexts[user_id] = []

                # 在添加当前消息之前获取现有历史记录
                history = list(chat_contexts.get(user_id, []))  # 获取副本

                # 如果历史记录超过限制，则进行裁剪
                if len(history) > context_limit:
                    history = history[-context_limit:]  # 保留最近的消息

                # 将历史消息添加到 API 请求列表中
                messages_to_send.extend(history)

                # 3. 将当前用户消息添加到 API 请求列表中
                messages_to_send.append({"role": "user", "content": message})

                # 4. 在准备 API 调用后更新持久上下文
                # 将用户消息添加到持久存储中
                stored_user_message = context_user_message if context_user_message is not None else message
                chat_contexts[user_id].append({"role": "user", "content": stored_user_message})
                # 如果需要，裁剪持久存储（在助手回复后会再次裁剪）
                if len(chat_contexts[user_id]) > context_limit + 1:  # +1 因为刚刚添加了用户消息
                    chat_contexts[user_id] = chat_contexts[user_id][-(context_limit + 1):]
                
                # 保存上下文到文件
                save_chat_contexts() # 在用户消息添加后保存一次

        else:
            # --- 处理工具调用（如提醒解析、总结） ---
            messages_to_send.append({"role": "user", "content": message})
            logger.info(f"工具调用 (store_context=False)，ID: {user_id}。仅发送提供的消息。")

        # --- 调用 API ---
        reply = call_chat_api_with_retry(messages_to_send, user_id, is_summary=is_summary)

        # --- 如果需要，存储助手回复到上下文中 ---
        if store_context:
            with queue_lock: # 再次获取锁来更新和保存
                if user_id not in chat_contexts:
                   chat_contexts[user_id] = []  # 安全初始化 (理论上此时应已存在)

                chat_contexts[user_id].append({"role": "assistant", "content": reply})

                if len(chat_contexts[user_id]) > context_limit:
                    chat_contexts[user_id] = chat_contexts[user_id][-context_limit:]
                
                # 保存上下文到文件
                save_chat_contexts() # 在助手回复添加后再次保存
        
        return reply

    except Exception as e:
        logger.error(f"Chat 调用失败 (ID: {user_id}): {str(e)}", exc_info=True)
        return "抱歉，我现在有点忙，稍后再聊吧。"



def strip_before_thought_tags(text):
    # 匹配并截取 </thought> 或 </think> 后面的内容
    if text is None:
        return None
    match = re.search(r'(?:</thought>|</think>)([\s\S]*)', text)
    if match:
        return match.group(1)
    else:
        return text

def call_chat_api_with_retry(messages_to_send, user_id, max_retries=2, is_summary=False):
    """
    调用 Chat API 并在第一次失败或返回空结果时重试。

    参数:
        messages_to_send (list): 要发送给 API 的消息列表。
        user_id (str): 用户或系统组件的标识符。
        max_retries (int): 最大重试次数。

    返回:
        str: API 返回的文本回复。
    """
    if _is_base_url_untrusted(DEEPSEEK_BASE_URL):
        logger.error("抱歉，您所使用的API服务商不受信任，请联系网站管理员")
        raise RuntimeError("抱歉，您所使用的API服务商不受信任，请联系网站管理员")

    attempt = 0
    while attempt <= max_retries:
        try:
            logger.debug(f"发送给 API 的消息 (ID: {user_id}): {messages_to_send}")
            response = _chat_completions_create(
                client,
                model=MODEL,
                messages=messages_to_send,
                temperature=TEMPERATURE,
                max_tokens=MAX_TOKEN,
                stream=False
            )
            if response.choices:
                # 检查API是否返回了空的消息内容
                message_content = response.choices[0].message.content
                if message_content is None:
                    logger.error(f"API返回了空的信息，可能是因为触发了安全检查机制，请修改Prompt并清空上下文再试 (ID: {user_id})")
                    logger.error(f"错误请求消息体模型: {MODEL}")
                    logger.error(json.dumps(messages_to_send, ensure_ascii=False, indent=2))
                    logger.error(f"完整响应对象: {response}")
                else:
                    content = message_content.strip()
                    if content and "[image]" not in content and content != "ext":
                        filtered_content = strip_before_thought_tags(content)
                        if filtered_content:
                            return filtered_content
            else:
                # 记录错误日志 - 无选择项
                logger.error(f"API返回了空的选择项 (ID: {user_id})")
                logger.error(f"错误请求消息体模型: {MODEL}")
                logger.error(json.dumps(messages_to_send, ensure_ascii=False, indent=2))
                logger.error(f"完整响应对象: {response}")

            # 如果到这里说明内容为空或过滤后为空
            if response.choices and response.choices[0].message.content is not None:
                logger.error(f"API返回了空的内容或内容被过滤 (ID: {user_id})")
            logger.error(f"错误请求消息体模型: {MODEL}")
            logger.error(json.dumps(messages_to_send, ensure_ascii=False, indent=2))

        except Exception as e:
            logger.error(f"错误请求消息体: {MODEL}")
            logger.error(json.dumps(messages_to_send, ensure_ascii=False, indent=2))
            error_info = str(e)
            logger.error(f"自动重试：第 {attempt + 1} 次调用 {MODEL}失败 (ID: {user_id}) 原因: {error_info}", exc_info=False)

            # 细化错误分类
            if "real name verification" in error_info:
                logger.error("\033[31m错误：API 服务商反馈请完成实名认证后再使用！\033[0m")
                break  # 终止循环，不再重试
            elif "rate limit" in error_info:
                logger.error("\033[31m错误：API 服务商反馈当前访问 API 服务频次达到上限，请稍后再试！\033[0m")
            elif "payment required" in error_info:
                logger.error("\033[31m错误：API 服务商反馈您正在使用付费模型，请先充值再使用或使用免费额度模型！\033[0m")
                break  # 终止循环，不再重试
            elif "user quota" in error_info or "is not enough" in error_info or "UnlimitedQuota" in error_info:
                logger.error("\033[31m错误：API 服务商反馈，你的余额不足，请先充值再使用! 如有余额，请检查令牌是否为无限额度。\033[0m")
                break  # 终止循环，不再重试
            elif "Api key is invalid" in error_info:
                logger.error("\033[31m错误：API 服务商反馈 API KEY 不可用，请检查配置选项！\033[0m")
            elif "service unavailable" in error_info:
                logger.error("\033[31m错误：API 服务商反馈服务器繁忙，请稍后再试！\033[0m")
            elif "sensitive words detected" in error_info or "sensitive" in error_info:
                logger.error("\033[31m错误：Prompt或消息中含有敏感词，无法生成回复，请联系API服务商！\033[0m")
                if ENABLE_SENSITIVE_CONTENT_CLEARING:
                    logger.warning(f"已开启敏感词自动清除上下文功能，开始清除用户 {user_id} 的聊天上下文和临时记忆")
                    clear_chat_context(user_id)
                    clear_memory_temp_files(user_id)  # 清除临时记忆文件
                break  # 终止循环，不再重试
            else:
                logger.error("\033[31m未知错误：" + error_info + "\033[0m")

        attempt += 1

    raise RuntimeError("抱歉，我现在有点忙，稍后再聊吧。")

def get_assistant_response(message, user_id, is_summary=False):
    """
    从辅助模型 API 获取响应，专用于判断型任务（表情、联网、提醒解析等）。
    不存储聊天上下文，仅用于辅助判断。

    参数:
        message (str): 要发送给辅助模型的消息。
        user_id (str): 用户或系统组件的标识符。

    返回:
        str: 辅助模型返回的文本回复。
    """
    if not assistant_client:
        logger.warning(f"辅助模型客户端未初始化，回退使用主模型。用户ID: {user_id}")
        # 回退到主模型
        return get_deepseek_response(message, user_id, store_context=False, is_summary=is_summary)
    
    try:
        logger.info(f"调用辅助模型 API - ID: {user_id}, 消息: {message[:100]}...")
        
        messages_to_send = [{"role": "user", "content": message}]
        
        # 调用辅助模型 API
        reply = call_assistant_api_with_retry(messages_to_send, user_id, is_summary=is_summary)
        
        return reply

    except Exception as e:
        logger.error(f"辅助模型调用失败 (ID: {user_id}): {str(e)}", exc_info=True)
        logger.warning(f"辅助模型调用失败，回退使用主模型。用户ID: {user_id}")
        # 回退到主模型
        return get_deepseek_response(message, user_id, store_context=False, is_summary=is_summary)

def call_assistant_api_with_retry(messages_to_send, user_id, max_retries=2, is_summary=False):
    """
    调用辅助模型 API 并在第一次失败或返回空结果时重试。

    参数:
        messages_to_send (list): 要发送给辅助模型的消息列表。
        user_id (str): 用户或系统组件的标识符。
        max_retries (int): 最大重试次数。

    返回:
        str: 辅助模型返回的文本回复。
    """
    attempt = 0
    while attempt <= max_retries:
        try:
            logger.debug(f"发送给辅助模型 API 的消息 (ID: {user_id}): {messages_to_send}")
            response = _chat_completions_create(
                assistant_client,
                model=ASSISTANT_MODEL,
                messages=messages_to_send,
                temperature=ASSISTANT_TEMPERATURE,
                max_tokens=ASSISTANT_MAX_TOKEN,
                stream=False
            )
            if response.choices:
                # 检查辅助模型API是否返回了空的消息内容
                message_content = response.choices[0].message.content
                if message_content is None:
                    logger.error(f"辅助模型API返回了空的信息，可能是因为触发了安全检查机制，请修改Prompt并清空上下文再试 (ID: {user_id})")
                    logger.error(f"辅助模型错误请求消息体: {ASSISTANT_MODEL}")
                    logger.error(json.dumps(messages_to_send, ensure_ascii=False, indent=2))
                    logger.error(f"完整响应对象: {response}")
                else:
                    content = message_content.strip()
                    if content and "[image]" not in content:
                        filtered_content = strip_before_thought_tags(content)
                        if filtered_content:
                            return filtered_content
            else:
                # 记录错误日志 - 无选择项
                logger.error(f"辅助模型API返回了空的选择项 (ID: {user_id})")
                logger.error(f"辅助模型错误请求消息体: {ASSISTANT_MODEL}")
                logger.error(json.dumps(messages_to_send, ensure_ascii=False, indent=2))
                logger.error(f"完整响应对象: {response}")

            # 如果到这里说明内容为空或过滤后为空
            if response.choices and response.choices[0].message.content is not None:
                logger.error(f"辅助模型API返回了空的内容或内容被过滤 (ID: {user_id})")
            logger.error(f"辅助模型错误请求消息体: {ASSISTANT_MODEL}")
            logger.error(json.dumps(messages_to_send, ensure_ascii=False, indent=2))

        except Exception as e:
            logger.error("辅助模型错误请求消息体:")
            logger.error(f"{ASSISTANT_MODEL}")
            logger.error(json.dumps(messages_to_send, ensure_ascii=False, indent=2))
            error_info = str(e)
            logger.error(f"辅助模型自动重试：第 {attempt + 1} 次调用失败 (ID: {user_id}) 原因: {error_info}", exc_info=False)

            # 细化错误分类
            if "real name verification" in error_info:
                logger.error("\033[31m错误：API 服务商反馈请完成实名认证后再使用！\033[0m")
                break  # 终止循环，不再重试
            elif "rate limit" in error_info:
                logger.error("\033[31m错误：API 服务商反馈当前访问 API 服务频次达到上限，请稍后再试！\033[0m")
            elif "payment required" in error_info:
                logger.error("\033[31m错误：API 服务商反馈您正在使用付费模型，请先充值再使用或使用免费额度模型！\033[0m")
                break  # 终止循环，不再重试
            elif "user quota" in error_info or "is not enough" in error_info or "UnlimitedQuota" in error_info:
                logger.error("\033[31m错误：API 服务商反馈，你的余额不足，请先充值再使用! 如有余额，请检查令牌是否为无限额度。\033[0m")
                break  # 终止循环，不再重试
            elif "Api key is invalid" in error_info:
                logger.error("\033[31m错误：API 服务商反馈 API KEY 不可用，请检查配置选项！\033[0m")
            elif "service unavailable" in error_info:
                logger.error("\033[31m错误：API 服务商反馈服务器繁忙，请稍后再试！\033[0m")
            elif "sensitive words detected" in error_info or "sensitive" in error_info:
                logger.error("\033[31m错误：提示词中含有敏感词，无法生成回复，请联系API服务商！\033[0m")
                if ENABLE_SENSITIVE_CONTENT_CLEARING:
                    logger.warning(f"已开启敏感词自动清除上下文功能，开始清除用户 {user_id} 的聊天上下文和临时记忆")
                    clear_chat_context(user_id)
                    clear_memory_temp_files(user_id)  # 清除临时记忆文件
                break  # 终止循环，不再重试
            else:
                logger.error("\033[31m未知错误：" + error_info + "\033[0m")

        attempt += 1

    raise RuntimeError("抱歉，辅助模型现在有点忙，稍后再试吧。")

def keep_alive():
    """
    定期检查监听列表，确保所有在 user_names 中的用户都被持续监听。
    如果发现有用户从监听列表中丢失，则会尝试重新添加。
    这是一个守护线程，用于增强程序的健壮性。
    """
    check_interval = 5  # 每30秒检查一次，避免过于频繁
    logger.info(f"窗口保活/监听守护线程已启动，每 {check_interval} 秒检查一次监听状态。")
    
    while True:
        try:
            # 获取当前所有正在监听的用户昵称集合
            with wx_operation_lock:
                current_listening_users = set(wx.listen.keys())
            
            # 获取应该被监听的用户昵称集合
            expected_users_to_listen = _get_runtime_listen_users()
            
            # 找出配置中应该监听但当前未在监听列表中的用户
            missing_users = expected_users_to_listen - current_listening_users
            
            if missing_users:
                logger.warning(f"检测到 {len(missing_users)} 个用户从监听列表中丢失: {', '.join(missing_users)}")
                for user in missing_users:
                    try:
                        logger.info(f"正在尝试重新添加用户 '{user}' 到监听列表...")
                        # 使用与程序启动时相同的回调函数 `message_listener` 重新添加监听
                        _wx_add_listener(user)
                        logger.info(f"已成功将用户 '{user}' 重新添加回监听列表。")
                    except Exception as e:
                        logger.error(f"重新添加用户 '{user}' 到监听列表时失败: {e}", exc_info=True)
            else:
                # 使用 debug 级别，因为正常情况下这条日志会频繁出现，避免刷屏
                logger.debug(f"监听列表状态正常，所有 {len(expected_users_to_listen)} 个目标用户都在监听中。")

        except Exception as e:
            # 捕获在检查过程中可能发生的任何意外错误，使线程能继续运行
            logger.error(f"keep_alive 线程在检查监听列表时发生未知错误: {e}", exc_info=True)
            
        # 等待指定间隔后再进行下一次检查
        time.sleep(check_interval)

def message_listener(msg, chat):
    global can_send_messages, bot_last_sent_msg
    who = chat.who 
    msgtype = msg.type
    original_content = msg.content
    sender = msg.sender
    msgattr = msg.attr
    logger.info(f'收到来自聊天窗口 "{who}" 中用户 "{sender}" 的原始消息 (类型: {msgtype}, 属性: {msgattr}): {original_content[:100]}')

    is_recent_echo = msgtype == 'text' and _is_recent_bot_sent_text(who, original_content)
    if is_recent_echo:
        bot_last_sent_msg[who] = msg
        logger.info(f"检测到机器人近期已发送的回显文本，已忽略。聊天: {who}, 发送者: {sender}, 属性: {msgattr}, 内容: {original_content[:100]}")
        return

    # 内置控制层同时使用气泡方向和发送账本识别自身消息。这里保持严格：
    # 一旦标记为 self 就不再改回用户消息，避免任何自问自答回路。
    if _is_self_stamped_message(sender, msgattr):
        bot_last_sent_msg[who] = msg
        logger.info(f"检测到机器人自身消息，已忽略。聊天: {who}, 发送者: {sender}, 属性: {msgattr}")
        return

    enabled_map = get_dynamic_config('LISTEN_ENABLED_USERS', globals().get('LISTEN_ENABLED_USERS', {}))
    if who in prompt_mapping and who not in _get_admin_nicknames() and not _listen_user_enabled(who, enabled_map):
        logger.info(f"用户 {who} 当前已停止监听，忽略本次消息。")
        return

    if msgattr == 'tickle':
        if "我拍了拍" in original_content:
            logger.info("检测到自己触发的拍一拍，已忽略。")
            return
        else:
            original_content = f"[收到拍一拍消息]：{original_content}"
    elif msgattr != 'friend':
        logger.info(f"非好友消息，已忽略。")
        return

    if msgtype == 'voice':
        voicetext = msg.to_text()
        original_content = (f"[语音消息]: {voicetext}")
    
    if msgtype == 'link':
        cardurl = msg.get_url()
        original_content = (f"[卡片链接]: {cardurl}")

    if msgtype == 'quote':
        # 引用消息处理
        quoted_msg = msg.quote_content
        if quoted_msg:
            original_content = f"[引用<{quoted_msg}>消息]: {msg.content}"
        else:
            original_content = msg.content
    
    if msgtype == 'merge':
        logger.info(f"收到合并转发消息，开始处理")
        mergecontent = msg.get_messages()
        logger.info(f"收到合并转发消息，处理完成")
        # mergecontent 是一个列表，每个元素是 [发送者, 内容, 时间]
        # 转换为多行文本，每行格式: [时间] 发送者: 内容
        if isinstance(mergecontent, list):
            merged_text_lines = []
            for item in mergecontent:
                if isinstance(item, list) and len(item) == 3:
                    sender, content, timestamp = item
                    # 修改这里的判断逻辑，正确处理WindowsPath对象
                    # 检查是否为WindowsPath对象
                    if hasattr(content, 'suffix') and str(content.suffix).lower() in ('.png', '.jpg', '.jpeg', '.gif', '.bmp'):
                        # 是WindowsPath对象且是图片
                        if get_dynamic_config('ENABLE_IMAGE_RECOGNITION', globals().get('ENABLE_IMAGE_RECOGNITION', True)):
                            try:
                                logger.info(f"开始识别图片: {str(content)}")
                                # 将WindowsPath对象转换为字符串
                                image_path = str(content)
                                # 保存当前状态
                                original_can_send_messages = can_send_messages
                                # 处理图片
                                content = recognize_image_with_moonshot(image_path, is_emoji=False)
                                if content:
                                    logger.info(f"图片识别成功: {content}")
                                    content = f"[图片识别结果]: {content}"
                                else:
                                    content = "[图片识别结果]: 无法识别图片内容"
                                # 确保状态恢复
                                can_send_messages = original_can_send_messages
                            except Exception as e:
                                content = "[图片识别失败]"
                                logger.error(f"图片识别失败: {e}")
                                # 确保状态恢复
                                can_send_messages = True
                        else:
                            content = "[图片]"
                    # 处理字符串路径的判断 (兼容性保留)
                    elif isinstance(content, str) and content.lower().endswith(('.png', '.jpg', '.jpeg', '.gif', '.bmp')):
                        if get_dynamic_config('ENABLE_IMAGE_RECOGNITION', globals().get('ENABLE_IMAGE_RECOGNITION', True)):
                            try:
                                logger.info(f"开始识别图片: {content}")
                                # 保存当前状态
                                original_can_send_messages = can_send_messages
                                # 处理图片
                                image_content = recognize_image_with_moonshot(content, is_emoji=False)
                                if image_content:
                                    logger.info(f"图片识别成功: {image_content}")
                                    content = f"[图片识别结果]: {image_content}"
                                else:
                                    content = "[图片识别结果]: 无法识别图片内容"
                                # 确保状态恢复
                                can_send_messages = original_can_send_messages
                            except Exception as e:
                                content = "[图片识别失败]"
                                logger.error(f"图片识别失败: {e}")
                                # 确保状态恢复
                                can_send_messages = True
                        else:
                            content = "[图片]"
                    merged_text_lines.append(f"[{timestamp}] {sender}: {content}")
                else:
                    merged_text_lines.append(str(item))
            merged_text = "\n".join(merged_text_lines)
            original_content = f"[合并转发消息]:\n{merged_text}"
        else:
            original_content = f"[合并转发消息]: {mergecontent}"
    
    # 在处理完所有消息类型后检查内容是否为空
    if not original_content:
        logger.info("消息内容为空，已忽略。")
        return

    # --- 管理员指令优先处理：/admin hot ... ---
    # 说明：无论是否在对话中，管理员指令都要优先生效（不走概率、不入队列、不联网检测）
    is_group_chat = is_user_group_chat(who)
    if _handle_admin_command_if_any(msg, who, sender, is_group_chat):
        return
    if _handle_jm_download_if_any(original_content, who, sender, is_group_chat):
        return


        
    should_process_this_message = False
    content_for_handler = original_content 

    # is_group_chat 已在管理员指令优先处理中计算

    if not is_group_chat: 
        if who in user_names:
            should_process_this_message = True
            logger.info(f"收到来自监听列表用户 {who} 的个人私聊消息，准备处理。")
        else:
            logger.info(f"收到来自用户 {sender} (聊天窗口 {who}) 的个人私聊消息，但用户 {who} 不在监听列表或发送者与聊天窗口不符，已忽略。")
    else: 
        processed_group_content = original_content 
        at_triggered = False
        keyword_triggered = False

        if not ACCEPT_ALL_GROUP_CHAT_MESSAGES and ENABLE_GROUP_AT_REPLY and ROBOT_WX_NAME:
            temp_content_after_at_check = processed_group_content
            
            unicode_at_pattern = f'@{re.escape(ROBOT_WX_NAME)}\u2005'
            space_at_pattern = f'@{re.escape(ROBOT_WX_NAME)} '
            exact_at_string = f'@{re.escape(ROBOT_WX_NAME)}'
            
            if re.search(unicode_at_pattern, processed_group_content):
                at_triggered = True
                temp_content_after_at_check = re.sub(unicode_at_pattern, '', processed_group_content, 1).strip()
            elif re.search(space_at_pattern, processed_group_content):
                at_triggered = True
                temp_content_after_at_check = re.sub(space_at_pattern, '', processed_group_content, 1).strip()
            elif processed_group_content.strip() == exact_at_string:
                at_triggered = True
                temp_content_after_at_check = ''
                
            if at_triggered:
                logger.info(f"群聊 '{who}' 中检测到 @机器人。")
                processed_group_content = temp_content_after_at_check

        if not at_triggered and ENABLE_GROUP_AT_REPLY and ROBOT_WX_NAME:
            at_triggered, temp_content_after_at_check = _strip_group_at_mention(processed_group_content)
            if at_triggered:
                processed_group_content = temp_content_after_at_check

        if ENABLE_GROUP_KEYWORD_REPLY:
            if any(keyword in processed_group_content for keyword in GROUP_KEYWORD_LIST):
                keyword_triggered = True
                logger.info(f"群聊 '{who}' 中检测到关键词。")
        
        if ENABLE_GROUP_KEYWORD_REPLY:
            keyword_triggered, temp_content_after_keyword_check = _strip_group_start_keyword(
                processed_group_content,
                GROUP_KEYWORD_LIST,
            )
            if keyword_triggered:
                processed_group_content = temp_content_after_keyword_check

        basic_trigger_met = ACCEPT_ALL_GROUP_CHAT_MESSAGES or at_triggered or keyword_triggered

        if basic_trigger_met:
            if not ACCEPT_ALL_GROUP_CHAT_MESSAGES:
                if at_triggered and keyword_triggered:
                    logger.info(f"群聊 '{who}' 消息因 @机器人 和关键词触发基本处理条件。")
                elif at_triggered:
                    logger.info(f"群聊 '{who}' 消息因 @机器人 触发基本处理条件。")
                elif keyword_triggered:
                    logger.info(f"群聊 '{who}' 消息因关键词触发基本处理条件。")
            else:
                logger.info(f"群聊 '{who}' 消息符合全局接收条件，触发基本处理条件。")

            if keyword_triggered and GROUP_KEYWORD_REPLY_IGNORE_PROBABILITY:
                should_process_this_message = True
                logger.info(f"群聊 '{who}' 消息因触发关键词且配置为忽略回复概率，将进行处理。")
            elif random.randint(1, 100) <= GROUP_CHAT_RESPONSE_PROBABILITY:
                should_process_this_message = True
                logger.info(f"群聊 '{who}' 消息满足基本触发条件并通过总回复概率 {GROUP_CHAT_RESPONSE_PROBABILITY}%，将进行处理。")
            else:
                should_process_this_message = False
                logger.info(f"群聊 '{who}' 消息满足基本触发条件，但未通过总回复概率 {GROUP_CHAT_RESPONSE_PROBABILITY}%，将忽略。")
        else:
            should_process_this_message = False
            logger.info(f"群聊 '{who}' 消息 (发送者: {sender}) 未满足任何基本触发条件（全局、@、关键词），将忽略。")
        
        if should_process_this_message:
            if not msgtype == 'image':
                content_for_handler = f"[群聊消息-来自群'{who}'-发送者:{sender}]:{processed_group_content}"
            else:
                content_for_handler = processed_group_content
            
            if not content_for_handler and at_triggered and not keyword_triggered: 
                logger.info(f"群聊 '{who}' 中单独 @机器人，处理后内容为空，仍将传递给后续处理器。")
    
    if should_process_this_message:
        msg.content = content_for_handler 
        logger.info(f'最终准备处理消息 from chat "{who}" by sender "{sender}": {msg.content[:100]}')
        
        # 保存用户最后发送的消息对象，用于拍一拍功能
        if not is_user_group_chat(who):  # 只在个人聊天中保存用户消息
            user_last_msg[who] = msg
            logger.debug(f"已保存用户 {who} 的最后消息对象")
        
        if msgtype == 'emotion':
            is_animation_emoji_in_original = True
        else:
            is_animation_emoji_in_original = False
        if is_animation_emoji_in_original and ENABLE_EMOJI_RECOGNITION:
            handle_emoji_message(msg, who)
        else:
            handle_wechat_message(msg, who)


def recognize_image_with_moonshot(image_path, is_emoji=False):
    """Use an OpenAI-compatible vision model to summarize an image for chat context."""
    global can_send_messages
    can_send_messages = False
    try:
        processed_image_path = str(image_path)
        api_key = _resolve_api_key(
            get_dynamic_config('MOONSHOT_API_KEY', globals().get('MOONSHOT_API_KEY', '')),
            'MOONSHOT_API_KEY',
            'OPENAI_API_KEY',
        ) or _resolve_api_key(get_dynamic_config('DEEPSEEK_API_KEY', globals().get('DEEPSEEK_API_KEY', '')), 'DEEPSEEK_API_KEY')
        if not api_key:
            logger.warning("图片识别未配置 API Key，已跳过识别。")
            return ""

        base_url = str(get_dynamic_config('MOONSHOT_BASE_URL', globals().get('MOONSHOT_BASE_URL', 'https://api.openai.com/v1')) or '').strip().rstrip('/')
        model = str(get_dynamic_config('MOONSHOT_MODEL', globals().get('MOONSHOT_MODEL', 'gpt-4o')) or 'gpt-4o').strip()
        temperature = float(get_dynamic_config('MOONSHOT_TEMPERATURE', globals().get('MOONSHOT_TEMPERATURE', 0.3)) or 0.3)
        detail = str(get_dynamic_config('MOONSHOT_IMAGE_DETAIL', globals().get('MOONSHOT_IMAGE_DETAIL', 'auto')) or 'auto').strip().lower()
        if detail not in ('low', 'high', 'auto', 'original'):
            detail = 'auto'
        mime_type = mimetypes.guess_type(processed_image_path)[0] or 'image/jpeg'

        with open(processed_image_path, 'rb') as img_file:
            image_content = base64.b64encode(img_file.read()).decode('utf-8')

        prompt = (
            "用中文简洁描述图片内容，重点保留画面主体，以及表格、证件、界面或聊天截图中的可见文字。"
            "不要臆测看不清的内容，不要说“这是一张图片”。"
            if not is_emoji else
            "用中文简洁描述这个表情包表达的情绪、含义和可见文字。不要扩写聊天回复。"
        )
        payload = {
            "model": model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": f"data:{mime_type};base64,{image_content}", "detail": detail}},
                    ],
                }
            ],
            "temperature": temperature,
        }
        response = requests.post(
            f"{base_url}/chat/completions",
            headers={
                'Authorization': f'Bearer {api_key}',
                'Content-Type': 'application/json',
            },
            json=payload,
            timeout=60,
        )
        response.raise_for_status()
        result = response.json()
        recognized_text = (result.get('choices') or [{}])[0].get('message', {}).get('content', '').strip()
        if not recognized_text:
            logger.warning(f"图片识别接口未返回文本: {result}")
            return ""

        prefix = "发送了表情包：" if is_emoji else "发送了图片："
        recognized_text = prefix + recognized_text
        logger.info(f"AI图片识别结果: {recognized_text}")

        if is_emoji and os.path.exists(processed_image_path):
            try:
                os.remove(processed_image_path)
                logger.debug(f"已清理临时表情: {processed_image_path}")
            except Exception as clean_err:
                logger.warning(f"清理临时表情图片失败: {clean_err}")
        return recognized_text
    except Exception as e:
        logger.error(f"调用AI识别图片失败: {str(e)}", exc_info=True)
        return ""
    finally:
        can_send_messages = True

def handle_emoji_message(msg, who):
    global emoji_timer
    global can_send_messages
    can_send_messages = False

    def timer_callback():
        with emoji_timer_lock:           
            handle_wechat_message(msg, who)
            emoji_timer = None       

    with emoji_timer_lock:
        if emoji_timer is not None:
            emoji_timer.cancel()
        emoji_timer = threading.Timer(3.0, timer_callback)
        emoji_timer.start()

def fetch_and_extract_text(url: str) -> Optional[str]:
    """
    获取给定 URL 的网页内容并提取主要文本。

    Args:
        url (str): 要抓取的网页链接。

    Returns:
        Optional[str]: 提取并清理后的网页文本内容（限制了最大长度），如果失败则返回 None。
    """
    try:
        # 基本 URL 格式验证 (非常基础)
        parsed_url = urlparse(url)
        if not all([parsed_url.scheme, parsed_url.netloc]):
             logger.warning(f"无效的URL格式，跳过抓取: {url}")
             return None

        headers = {'User-Agent': REQUESTS_USER_AGENT}
        logger.info(f"开始抓取链接内容: {url}")
        response = requests.get(url, headers=headers, timeout=REQUESTS_TIMEOUT, allow_redirects=True)
        response.raise_for_status()  # 检查HTTP请求是否成功 (状态码 2xx)

        # 检查内容类型，避免处理非HTML内容（如图片、PDF等）
        content_type = response.headers.get('Content-Type', '').lower()
        if 'html' not in content_type:
            logger.warning(f"链接内容类型非HTML ({content_type})，跳过文本提取: {url}")
            return None

        # 使用BeautifulSoup解析HTML
        # 指定 lxml 解析器以获得更好的性能和兼容性
        soup = BeautifulSoup(response.content, 'lxml') # 使用 response.content 获取字节流，让BS自动处理编码

        # --- 文本提取策略 ---
        # 尝试查找主要内容区域 (这部分可能需要根据常见网站结构调整优化)
        main_content_tags = ['article', 'main', '.main-content', '#content', '.post-content'] # 示例选择器
        main_text = ""
        for tag_selector in main_content_tags:
            element = soup.select_one(tag_selector)
            if element:
                main_text = element.get_text(separator='\n', strip=True)
                break # 找到一个就停止

        # 如果没有找到特定的主要内容区域，则获取整个 body 的文本作为备选
        if not main_text and soup.body:
            main_text = soup.body.get_text(separator='\n', strip=True)
        elif not main_text: # 如果连 body 都没有，则使用整个 soup
             main_text = soup.get_text(separator='\n', strip=True)

        # 清理文本：移除过多空行
        lines = [line for line in main_text.splitlines() if line.strip()]
        cleaned_text = '\n'.join(lines)

        # 限制内容长度
        if len(cleaned_text) > MAX_WEB_CONTENT_LENGTH:
            cleaned_text = cleaned_text[:MAX_WEB_CONTENT_LENGTH] + "..." # 截断并添加省略号
            logger.info(f"网页内容已提取，并截断至 {MAX_WEB_CONTENT_LENGTH} 字符。")
        elif cleaned_text:
            logger.info(f"成功提取网页文本内容 (长度 {len(cleaned_text)}).")
        else:
            logger.warning(f"未能从链接 {url} 提取到有效文本内容。")
            return None # 如果提取后为空，也视为失败

        return cleaned_text

    except requests.exceptions.Timeout:
        logger.error(f"抓取链接超时 ({REQUESTS_TIMEOUT}秒): {url}")
        return None
    except requests.exceptions.RequestException as e:
        logger.error(f"抓取链接时发生网络错误: {url}, 错误: {e}")
        return None
    except Exception as e:
        # 捕获其他可能的错误，例如 BS 解析错误
        logger.error(f"处理链接时发生未知错误: {url}, 错误: {e}", exc_info=True)
        return None

# 辅助函数：将用户消息记录到记忆日志 (如果启用)
def log_user_message_to_memory(username, original_content):
    """将用户的原始消息记录到记忆日志文件。"""
    if ENABLE_MEMORY:
        try:
            prompt_name = prompt_mapping.get(username, username)
            safe_username = sanitize_user_id_for_filename(username)
            safe_prompt_name = sanitize_user_id_for_filename(prompt_name)
            log_file = os.path.join(root_dir, MEMORY_TEMP_DIR, f'{safe_username}_{safe_prompt_name}_log.txt')
            log_entry = f"{datetime.now().strftime('%Y-%m-%d %A %H:%M:%S')} | [{username}] {original_content}\n"
            os.makedirs(os.path.dirname(log_file), exist_ok=True)
            
            # 增强编码处理的写入
            try:
                with open(log_file, 'a', encoding='utf-8') as f:
                    f.write(log_entry)
            except UnicodeEncodeError as e:
                logger.warning(f"UTF-8编码失败，尝试清理特殊字符: {log_file}, 错误: {e}")
                # 清理无法编码的字符
                clean_content = original_content.encode('utf-8', errors='ignore').decode('utf-8')
                clean_log_entry = f"{datetime.now().strftime('%Y-%m-%d %A %H:%M:%S')} | [{username}] {clean_content}\n"
                with open(log_file, 'a', encoding='utf-8') as f:
                    f.write(clean_log_entry)
                logger.info(f"已清理特殊字符并写入记忆日志: {log_file}")
        except Exception as write_err:
             logger.error(f"写入用户 {username} 的记忆日志失败: {write_err}")

# --- 文本指令处理 ---
def _extract_command_from_text(raw_text: str) -> Optional[str]:
    try:
        if not isinstance(raw_text, str):
            return None
        text = raw_text.strip()
        # 群聊前缀形如: [群聊消息-来自群'XXX'-发送者:YYY]:实际内容
        if text.startswith("[群聊消息-"):
            sep = "]:"
            idx = text.find(sep)
            if idx != -1:
                text = text[idx + len(sep):].strip()
        # 仅识别以'/'开头的首行
        first_line = text.splitlines()[0].strip()
        if first_line.startswith('/'):
            return first_line
        return None
    except Exception:
        return None

def _update_config_boolean(key: str, value: bool) -> bool:
    """在 config.py 中更新布尔配置，同时更新内存变量。失败返回 False。"""
    try:
        config_path = os.path.join(root_dir, 'config.py')
        if not os.path.exists(config_path):
            logger.error(f"配置文件不存在: {config_path}")
            return False
        with open(config_path, 'r', encoding='utf-8') as f:
            content = f.read()
        pattern = rf"^({re.escape(key)})\s*=\s*(True|False|.+)$"
        replacement = f"{key} = {str(bool(value))}"
        new_content, count = re.subn(pattern, replacement, content, flags=re.M)
        if count == 0:
            # 若不存在该项，则追加
            new_content = content.rstrip("\n") + f"\n\n{replacement}\n"
        tmp_path = config_path + '.tmp'
        with open(tmp_path, 'w', encoding='utf-8') as f:
            f.write(new_content)
        shutil.move(tmp_path, config_path)
        # 同步到内存
        try:
            globals()[key] = bool(value)
        except Exception as e:
            logger.warning(f"更新内存配置失败 {key}: {e}")
        return True
    except Exception as e:
        logger.error(f"更新配置 {key} 失败: {e}")
        return False

def _schedule_restart(reason: str = "指令触发"):
    """延迟1.5秒执行重启，尽量保证提示消息已发送。"""
    def _do_restart():
        try:
            # 重启前清理与保存
            with queue_lock:
                save_chat_contexts()
            if get_dynamic_config('ENABLE_AUTO_MESSAGE', ENABLE_AUTO_MESSAGE):
                save_user_timers()
            if ENABLE_REMINDERS:
                with recurring_reminder_lock:
                    save_recurring_reminders()
            if 'async_http_handler' in globals() and isinstance(async_http_handler, AsyncHTTPHandler):
                try:
                    async_http_handler.close()
                except Exception:
                    pass
            clean_up_temp_files()
            logger.info(f"正在执行重启 (原因: {reason}) ...")
            os.execv(sys.executable, ['python'] + sys.argv)
        except Exception as e:
            logger.error(f"执行重启失败: {e}", exc_info=True)
    threading.Timer(1.5, _do_restart).start()

def _handle_text_command_if_any(original_content: str, user_id: str) -> bool:
    """
    如检测到命令则执行并回复用户，返回 True 表示已处理并阻止后续流程。
    支持的命令：
    /重启 或 /re - 重启程序
    /关闭主动消息 或 /da - 关闭主动消息功能
    /开启主动消息 或 /ea - 开启主动消息功能
    /清除临时记忆 或 /cl - 清除当前聊天的临时上下文与记忆
    /允许语音通话 或 /ev - 允许使用语音通话提醒
    /禁止语音通话 或 /dv - 禁止使用语音通话提醒
    /总结 或 /ms - 立即进行一次临时记忆总结成记忆片段
    """
    try:
        # 动态检查文本命令开关
        if not get_dynamic_config('ENABLE_TEXT_COMMANDS', ENABLE_TEXT_COMMANDS):
            return False
        cmd = _extract_command_from_text(original_content)
        if not cmd:
            return False

        normalized = cmd.strip().replace('：', ':')
        reply_text = None

        if normalized == '/重启' or normalized == '/re':
            reply_text = '重启程序中，请稍后...'
            command_label = '[命令]/重启' if normalized == '/重启' else '[命令]/re'
            send_reply(user_id, user_id, user_id, command_label, reply_text, is_system_message=True)
            _schedule_restart('用户指令重启')
            return True

        if normalized == '/关闭主动消息' or normalized == '/da':
            ok = _update_config_boolean('ENABLE_AUTO_MESSAGE', False)
            reply_text = '已关闭主动消息功能。' if ok else '关闭失败，请稍后再试。'
            command_label = '[命令]/关闭主动消息' if normalized == '/关闭主动消息' else '[命令]/da'
            send_reply(user_id, user_id, user_id, command_label, reply_text, is_system_message=True)
            return True

        if normalized == '/开启主动消息' or normalized == '/ea':
            ok = _update_config_boolean('ENABLE_AUTO_MESSAGE', True)
            reply_text = '已开启主动消息功能。' if ok else '开启失败，请稍后再试。'
            command_label = '[命令]/开启主动消息' if normalized == '/开启主动消息' else '[命令]/ea'
            send_reply(user_id, user_id, user_id, command_label, reply_text, is_system_message=True)
            return True

        if normalized == '/清除临时记忆' or normalized == '/cl':
            try:
                clear_chat_context(user_id)
                clear_memory_temp_files(user_id)
                reply_text = '已清除当前聊天的临时上下文与临时记忆日志。'
            except Exception as e:
                logger.error(f"清除临时记忆失败: {e}")
                reply_text = '清除失败，请稍后再试。'
            command_label = '[命令]/清除临时记忆' if normalized == '/清除临时记忆' else '[命令]/cl'
            send_reply(user_id, user_id, user_id, command_label, reply_text, is_system_message=True)
            return True

        if normalized == '/允许语音通话' or normalized == '/ev':
            ok = _update_config_boolean('USE_VOICE_CALL_FOR_REMINDERS', True)
            reply_text = '已允许使用语音通话提醒。' if ok else '操作失败，请稍后再试。'
            command_label = '[命令]/允许语音通话' if normalized == '/允许语音通话' else '[命令]/ev'
            send_reply(user_id, user_id, user_id, command_label, reply_text, is_system_message=True)
            return True

        if normalized == '/禁止语音通话' or normalized == '/dv':
            ok = _update_config_boolean('USE_VOICE_CALL_FOR_REMINDERS', False)
            reply_text = '已禁止使用语音通话提醒。' if ok else '操作失败，请稍后再试。'
            command_label = '[命令]/禁止语音通话' if normalized == '/禁止语音通话' else '[命令]/dv'
            send_reply(user_id, user_id, user_id, command_label, reply_text, is_system_message=True)
            return True

        if normalized == '/总结' or normalized == '/ms':
            try:
                # 立即进行一次临时记忆总结，无论ENABLE_MEMORY是否启用
                reply_text = '正在进行记忆总结，请稍后...'
                command_label = '[命令]/总结' if normalized == '/总结' else '[命令]/ms'
                send_reply(user_id, user_id, user_id, command_label, reply_text, is_system_message=True)
                
                # 调用记忆总结功能，跳过记忆条目检查
                summarize_and_save(user_id, skip_check=True)
                
                # 发送完成消息
                success_text = '记忆总结已完成，记忆片段已保存。'
                send_reply(user_id, user_id, user_id, command_label, success_text, is_system_message=True)
                
            except Exception as e:
                logger.error(f"执行记忆总结失败: {e}")
                error_text = '记忆总结失败，请稍后再试。'
                send_reply(user_id, user_id, user_id, command_label, error_text, is_system_message=True)
            return True

        # 未匹配命令
        return False
    except Exception as e:
        logger.error(f"处理文本命令失败: {e}", exc_info=True)
        return False

def handle_wechat_message(msg, who):
    """
    处理微信消息，包括提醒、图片/表情、链接内容获取和常规聊天。
    """
    global can_send_messages # 引用全局变量以控制发送状态
    try:
        username = who
        # 获取原始消息内容
        original_content = getattr(msg, 'content', None) or getattr(msg, 'text', None)
        if not original_content and getattr(msg, 'type', None) in ('image', 'emotion'):
            original_content = '[image]' if getattr(msg, 'type', None) == 'image' else '[emotion]'

        # 如果消息内容为空，则直接返回
        if not original_content:
            logger.warning("收到的消息没有内容。")
            return

        # 文本指令优先处理（如/重启、/清除临时记忆等）
        try:
            if _handle_text_command_if_any(original_content, username):
                return
        except Exception as e:
            logger.error(f"指令解析失败: {e}")

        # 重置该用户的自动消息计时器
        on_user_message(username)

        # --- 1. 提醒检查 (基于原始消息内容) ---
        reminder_keywords = ["每日","每天","提醒","提醒我", "定时", "分钟后", "小时后", "计时", "闹钟", "通知我", "叫我", "提醒一下", "倒计时", "稍后提醒", "稍后通知", "提醒时间", "设置提醒", "喊我"]
        if ENABLE_REMINDERS and any(keyword in original_content for keyword in reminder_keywords):
            logger.info(f"检测到可能的提醒请求，用户 {username}: {original_content}")
            # 尝试解析并设置提醒
            reminder_set = try_parse_and_set_reminder(original_content, username)
            # 如果成功设置了提醒，则处理完毕，直接返回
            if reminder_set:
                logger.info(f"成功为用户 {username} 设置提醒，消息处理结束。")
                return # 停止进一步处理此消息

        # --- 2. 图片/表情处理 (基于原始消息内容) ---
        img_path = None         # 图片路径
        is_emoji = False        # 是否为表情包
        # processed_content 初始化为原始消息，后续步骤可能修改它
        processed_content = original_content

        # 检查是否为图片文件路径
        if msg.type == 'image':
            if get_dynamic_config('ENABLE_IMAGE_RECOGNITION', globals().get('ENABLE_IMAGE_RECOGNITION', True)):
                # 三次重试机制下载图片
                img_path = None
                for attempt in range(3):
                    try:
                        img_path = msg.download()
                        if img_path and os.path.exists(str(img_path)):
                            logger.info(f"图片下载成功 (第{attempt + 1}次尝试): {img_path}")
                            break
                        else:
                            logger.warning(f"图片下载返回空路径 (第{attempt + 1}次尝试)")
                    except AttributeError as attr_err:
                        logger.warning(f"控件属性错误 (第{attempt + 1}次): {attr_err}")
                    except Exception as e:
                        logger.warning(f"图片下载异常 (第{attempt + 1}次): {e}")
                    
                    if attempt < 2:
                        time.sleep(1.5)  # 增加等待时间到1.5秒
                
                if img_path:
                    is_emoji = False
                    processed_content = None # 标记为None，稍后会被识别结果替换
                    logger.info(f"检测到图片消息，准备识别: {img_path}")
                else:
                    logger.error("图片下载失败，已重试3次")
                    logger.error("图片识别功能异常，请检查图片模型、API 地址、密钥与网络连接。")
            else:
                logger.info("检测到图片消息，但图片识别功能已禁用。")

        # 检查是否为动画表情
        elif msg.type == 'emotion':
            if get_dynamic_config('ENABLE_EMOJI_RECOGNITION', globals().get('ENABLE_EMOJI_RECOGNITION', True)):
                # 三次重试机制截图表情
                img_path = None
                for attempt in range(3):
                    try:
                        img_path = msg.capture() # 截图
                        if img_path:
                            logger.info(f"表情截图成功 (第{attempt + 1}次尝试): {img_path}")
                            break
                        else:
                            logger.warning(f"表情截图失败 (第{attempt + 1}次尝试)")
                    except Exception as e:
                        logger.warning(f"表情截图异常 (第{attempt + 1}次尝试): {e}")
                    
                    if attempt < 2:  # 不是最后一次尝试
                        time.sleep(0.5)  # 等待0.5秒后重试
                
                if img_path:
                    is_emoji = True
                    processed_content = None # 标记为None，稍后会被识别结果替换
                    logger.info("检测到动画表情，准备截图识别...")
                else:
                    logger.error("表情截图失败，已重试3次")
            else:
                clean_up_temp_files() # 清理可能的临时文件
                logger.info("检测到动画表情，但表情识别功能已禁用。")

        # 如果需要进行图片/表情识别
        if img_path:
            logger.info(f"开始识别图片/表情 - 用户 {username}: {img_path}")
            # 调用识别函数
            recognized_text = recognize_image_with_moonshot(img_path, is_emoji=is_emoji)
            # 使用识别结果或回退占位符更新 processed_content
            processed_content = recognized_text if recognized_text else ("[图片]" if not is_emoji else "[动画表情]")
            clean_up_temp_files() # 清理临时截图文件
            can_send_messages = True # 确保识别后可以发送消息
            logger.info(f"图片/表情识别完成，结果: {processed_content}")

        # --- 3. 链接内容获取 (仅当ENABLE_URL_FETCHING为True且当前非图片/表情处理流程时) ---
        fetched_web_content = None
        # 只有在启用了URL抓取，并且当前处理的不是图片/表情（即processed_content不为None）时才进行
        if ENABLE_URL_FETCHING and processed_content is not None:
            # 使用正则表达式查找 URL
            url_pattern = r'https?://[^\s<>"]+|www\.[^\s<>"]+'
            urls_found = re.findall(url_pattern, original_content) # 仍在原始消息中查找URL

            if urls_found:
                # 优先处理第一个找到的有效链接
                url_to_fetch = urls_found[0]
                logger.info(f"检测到链接，用户 {username}，准备抓取: {url_to_fetch}")
                # 调用辅助函数抓取和提取文本
                fetched_web_content = fetch_and_extract_text(url_to_fetch)

                if fetched_web_content:
                    logger.info(f"成功获取链接内容摘要 (长度 {len(fetched_web_content)})。")
                    # 构建包含链接摘要的新消息内容，用于发送给AI
                    # 注意：这里替换了 processed_content，AI将收到包含原始消息和链接摘要的组合信息
                    processed_content = f"用户发送了消息：\"{original_content}\"\n其中包含的链接的主要内容摘要如下（可能不完整）：\n---\n{fetched_web_content}\n---\n"
                else:
                    logger.warning(f"未能从链接 {url_to_fetch} 提取有效文本内容。将按原始消息处理。")
                    # 如果抓取失败，processed_content 保持不变（可能是原始文本，或图片/表情占位符）
            # else: (如果没找到URL) 不需要操作，继续使用当前的 processed_content

        # --- 4. 记录用户消息到记忆 (如果启用) ---
        log_user_message_to_memory(username, processed_content)

        # --- 5. 将最终处理后的消息加入队列 ---
        # 只有在 processed_content 有效时才加入队列
        if processed_content:
            # 获取当前时间戳，添加到消息内容前
            current_time_str = datetime.now().strftime("%Y-%m-%d %A %H:%M:%S")
            content_with_time = f"[{current_time_str}] {processed_content}" # 使用最终处理过的内容
            logger.info(f"准备将处理后的消息加入队列 - 用户 {username}: {content_with_time[:150]}...") # 日志截断防止过长

            sender_name = username # 发送者名字（对于好友聊天，who就是username）

            # 使用锁保护对共享队列的访问
            with queue_lock:
                # 如果用户队列不存在，则初始化
                if username not in user_queues:
                    user_queues[username] = {
                        'messages': [content_with_time],
                        'sender_name': sender_name,
                        'username': username,
                        'last_message_time': time.time()
                    }
                    logger.info(f"已为用户 {sender_name} 初始化消息队列并加入消息。")
                else:
                    # 用户队列已存在，追加消息并管理队列长度
                    user_queues[username]['messages'].append(content_with_time)
                    # 更新最后消息时间戳
                    user_queues[username]['last_message_time'] = time.time()
                    logger.info(f"用户 {sender_name} 的消息已加入队列（当前 {len(user_queues[username]['messages'])} 条）并更新时间。")
        else:
            # 如果经过所有处理后 processed_content 变为 None 或空字符串，则记录警告
            logger.warning(f"在处理后未找到用户 {username} 的可处理内容。原始消息: '{original_content}'")

    except Exception as e:
        can_send_messages = True # 确保发生错误时可以恢复发送消息
        logger.error(f"消息处理失败 (handle_wechat_message): {str(e)}", exc_info=True)

def check_inactive_users():
    global can_send_messages
    while True:
        try:
            current_time = time.time()
            inactive_users = []
            with queue_lock:
                for username, user_data in user_queues.items():
                    last_time = user_data.get('last_message_time', 0)
                    if current_time - last_time > QUEUE_WAITING_TIME and can_send_messages and not is_sending_message:
                        inactive_users.append(username)

            for username in inactive_users:
                try:
                    process_user_messages(username)
                except Exception as exc:
                    # 单个用户处理失败不能让整个普通回复线程永久退出。
                    logger.error(f"处理用户 {username} 的消息失败，普通回复线程将继续运行: {exc}", exc_info=True)
        except Exception as exc:
            logger.error(f"普通回复检查线程发生异常，将继续运行: {exc}", exc_info=True)

        time.sleep(1)  # 每秒检查一次

def process_user_messages(user_id):
    """处理指定用户的消息队列，包括可能的联网搜索。"""
    global can_send_messages # 引用全局变量

    with queue_lock:
        if user_id not in user_queues:
            return
        # 从队列获取数据并移除该用户条目
        user_data = user_queues.pop(user_id)
        messages = user_data['messages']
        sender_name = user_data['sender_name']
        username = user_data['username'] # username 可能是群聊名或好友昵称

    messages = _filter_recent_bot_echo_messages(user_id, messages)
    if not messages:
        logger.info(f"用户 {user_id} 的待处理队列全部为机器人回复回显，已停止本轮处理。")
        return

    # 合并消息
    merged_message = ' '.join(messages)
    logger.info(f"开始处理用户 '{sender_name}' (ID: {user_id}) 的合并消息: {merged_message[:100]}...")

    # 检查是否为主动消息
    is_auto_message = "触发主动发消息：" in merged_message
    
    reply = None
    online_info = None

    try:
        force_knowledge_answer = should_use_knowledge_base(merged_message)
        knowledge_chunks = []
        if _knowledge_base_enabled() and (_knowledge_auto_search_enabled() or force_knowledge_answer):
            knowledge_chunks = search_knowledge_base(
                merged_message,
                top_k=_get_knowledge_top_k(),
                min_score=_get_knowledge_min_score(),
                user_id=user_id,
            )
        use_knowledge_base = bool(knowledge_chunks) or force_knowledge_answer

        # --- 新增：联网搜索逻辑 ---
        if ENABLE_ONLINE_API and not use_knowledge_base:
            # 1. 检测是否需要联网
            search_content = needs_online_search(merged_message, user_id)
            if search_content:
                # 2. 如果需要，调用在线 API
                logger.info(f"尝试为用户 {user_id} 执行在线搜索...")
                merged_message = f"用户原始信息：\n{merged_message}\n\n需要进行联网搜索的信息：\n{search_content}"
                online_info = get_online_model_response(merged_message, user_id)

                if online_info:
                    # 3. 如果成功获取在线信息，构建新的提示给主 AI
                    logger.info(f"成功获取在线信息，为用户 {user_id} 准备最终回复...")
                    # 结合用户原始问题、在线信息，让主 AI 生成最终回复
                    # 注意：get_deepseek_response 会自动加载用户的 prompt 文件 (角色设定)
                    final_prompt = f"""
用户的原始问题是：
"{merged_message}"

根据以下联网搜索到的参考信息：
---
{online_info}
---

请结合你的角色设定，以自然的方式回答用户的原始问题。请直接给出回答内容，不要提及你是联网搜索的。
"""
                    # 调用主 AI 生成最终回复，存储上下文
                    reply = get_deepseek_response(final_prompt, user_id, store_context=True)
                    # 这里可以考虑如果在线信息是错误消息（如"在线搜索有点忙..."），是否要特殊处理
                    # 当前逻辑是：即使在线搜索返回错误信息，也会让主AI尝试基于这个错误信息来回复

                else:
                    # 在线搜索失败或未返回有效信息
                    logger.warning(f"在线搜索未能获取有效信息，用户: {user_id}。将按常规流程处理。")
                    # 这里可以选择发送一个错误提示，或者直接回退到无联网信息的回复
                    # 当前选择回退：下面会执行常规的 get_deepseek_response
                    pass # 继续执行下面的常规流程

        # --- 常规回复逻辑 (如果未启用联网、检测不需要联网、或联网失败) ---
        if reply is None: # 只有在尚未通过联网逻辑生成回复时才执行
            if use_knowledge_base:
                logger.info(
                    f"为用户 {user_id} 执行知识库增强回复，命中 {len(knowledge_chunks)} 个片段，"
                    f"force={force_knowledge_answer}。"
                )
                final_prompt = build_knowledge_augmented_prompt(merged_message, knowledge_chunks)
                reply = get_deepseek_response(final_prompt, user_id, store_context=True, context_user_message=merged_message)
            else:
                logger.info(f"为用户 {user_id} 执行常规回复（无联网信息）。")
                reply = get_deepseek_response(merged_message, user_id, store_context=True)

        # --- 发送最终回复 ---
        if reply:
            # 如果回复中包含思考标签（如 Deepseek R1），移除它
            if "</think>" in reply:
                reply = reply.split("</think>", 1)[1].strip()

            # 屏蔽记忆片段发送（如果包含）
            if "## 记忆片段" not in reply:
                send_reply(user_id, sender_name, username, merged_message, reply)
            else:
                logger.info(f"回复包含记忆片段标记，已屏蔽发送给用户 {user_id}。")
        else:
            logger.error(f"未能为用户 {user_id} 生成任何回复。")
            
    except Exception as e:
        if is_auto_message:
            # 如果是主动消息出错，只记录日志，不发送错误消息给用户
            logger.error(f"主动消息处理失败 (用户: {user_id}): {str(e)}")
            logger.info(f"主动消息API调用失败，已静默处理，不发送错误提示给用户 {user_id}")
        else:
            # 如果是正常用户消息出错，记录日志并重新抛出异常（保持原有的错误处理逻辑）
            logger.error(f"用户消息处理失败 (用户: {user_id}): {str(e)}")
            raise
def _visible_reply_char_count(text):
    return len(re.sub(r'\s+', '', str(text or '')))

def _trim_text_to_visible_chars(text, max_chars):
    text = str(text or '').strip()
    if max_chars <= 0:
        return ''
    kept = []
    visible_count = 0
    for char in text:
        if char.isspace():
            if kept and (not kept[-1].isspace()):
                kept.append(char)
            continue
        if visible_count >= max_chars:
            break
        kept.append(char)
        visible_count += 1
    return ''.join(kept).strip()

def apply_reply_length_safety_limit(parts):
    """发送前兜底，防止模型偶发刷屏；优先保留完整短句。"""
    if not _reply_length_limit_enabled():
        return parts

    max_segments, max_chars = _get_reply_length_limits()
    control_tokens = {'[tickle]', '[tickle_self]', '[recall]'}
    limited_parts = []
    text_segments = 0
    used_chars = 0

    for part in parts:
        if part in control_tokens:
            if len(limited_parts) < max_segments:
                limited_parts.append(part)
            continue

        if text_segments >= max_segments:
            break

        remaining_chars = max_chars - used_chars
        if remaining_chars <= 0:
            break

        part_chars = _visible_reply_char_count(part)
        if part_chars <= remaining_chars:
            candidate = str(part).strip()
        else:
            candidate = _trim_text_to_visible_chars(part, remaining_chars)

        if not candidate:
            break

        limited_parts.append(candidate)
        text_segments += 1
        used_chars += _visible_reply_char_count(candidate)

    if len(limited_parts) != len(parts) or sum(_visible_reply_char_count(p) for p in limited_parts if p not in control_tokens) < sum(_visible_reply_char_count(p) for p in parts if p not in control_tokens):
        logger.warning(
            f"回复长度兜底已生效：原始分段 {len(parts)} 条，发送 {len(limited_parts)} 条，文本约 {used_chars}/{max_chars} 字"
        )

    return limited_parts

def send_reply(user_id, sender_name, username, original_merged_message, reply, is_system_message=False):
    """发送回复消息，可能分段发送，并管理发送标志。
    
    Args:
        is_system_message: 如果为True，则不记录到Memory_Temp且不进行表情判断
    """
    global is_sending_message
    if not reply:
        logger.warning(f"尝试向 {user_id} 发送空回复。")
        return

    # --- 如果正在发送，等待 ---
    wait_start_time = time.time()
    MAX_WAIT_SENDING = 15.0  # 最大等待时间（秒）
    while is_sending_message:
        if time.time() - wait_start_time > MAX_WAIT_SENDING:
            logger.warning(f"等待 is_sending_message 标志超时，准备向 {user_id} 发送回复，继续执行。")
            break  # 避免无限等待
        logger.debug(f"等待向 {user_id} 发送回复，另一个发送正在进行中。")
        time.sleep(0.5)  # 短暂等待

    try:
        is_sending_message = True  # <<< 在发送前设置标志
        logger.info(f"准备向 {sender_name} (用户ID: {user_id}) 发送消息")

        # --- 表情包发送逻辑 ---
        emoji_path = None
        if ENABLE_EMOJI_SENDING and not is_system_message:
            emotion = is_emoji_request(reply)
            if emotion:
                logger.info(f"触发表情请求（概率{EMOJI_SENDING_PROBABILITY}%） 用户 {user_id}，情绪: {emotion}")
                emoji_path = send_emoji(emotion)

        # --- 文本消息处理 ---
        reply = remove_timestamps(reply)
        if REMOVE_PARENTHESES:
            reply = remove_parentheses_and_content(reply)
        parts = split_message_with_context(reply)
        parts = apply_reply_length_safety_limit(parts)

        if not parts:
            logger.warning(f"回复消息在分割/清理后为空，无法发送给 {user_id}。")
            is_sending_message = False
            return

        # --- 构建消息队列（文本+表情+拍一拍随机插入）---
        message_actions = []
        for part in parts:
            if part == '[tickle]':
                message_actions.append(('tickle', part))
            elif part == '[tickle_self]':
                message_actions.append(('tickle_self', part))
            elif part == '[recall]':
                message_actions.append(('recall', part))
            else:
                message_actions.append(('text', part))
        
        if emoji_path and (not _reply_length_limit_enabled() or len(message_actions) < _get_reply_length_limits()[0]):
            # 随机选择插入位置（0到len(message_actions)之间，包含末尾）
            insert_pos = random.randint(0, len(message_actions))
            message_actions.insert(insert_pos, ('emoji', emoji_path))

        # --- 发送混合消息队列 ---
        for idx, (action_type, content) in enumerate(message_actions):
            if action_type == 'emoji':
                # 表情包发送三次重试
                success = False
                for attempt in range(3):
                    try:
                        if _wx_send_file(user_id, content):
                            logger.info(f"已向 {user_id} 发送表情包")
                            success = True
                            break
                        else:
                            logger.warning(f"发送表情包失败，尝试第 {attempt + 1} 次")
                    except Exception as e:
                        logger.warning(f"发送表情包异常，尝试第 {attempt + 1} 次: {str(e)}")
                    
                    if attempt < 2:  # 不是最后一次尝试
                        time.sleep(0.5)  # 短暂等待后重试
                
                if not success:
                    logger.error(f"表情包发送失败，已重试3次")
                else:
                    time.sleep(random.uniform(0.5, 1.5))  # 表情包发送后随机延迟
            elif action_type == 'tickle':
                # 处理[tickle] - 拍一拍用户
                try:
                    if user_id in user_last_msg and user_last_msg[user_id]:
                        user_last_msg[user_id].tickle()
                        logger.info(f"已拍一拍用户 {user_id}")
                    else:
                        logger.warning(f"无法拍一拍用户 {user_id}，找不到用户最后发送的消息")
                except Exception as e:
                    logger.error(f"拍一拍用户失败: {str(e)}")
                time.sleep(random.uniform(2.0, 3.0))  # 拍一拍后延迟
            elif action_type == 'tickle_self':
                # 处理[tickle_self] - 拍一拍机器人自己的消息
                try:
                    global bot_last_sent_msg
                    if bot_last_sent_msg and user_id in bot_last_sent_msg and bot_last_sent_msg[user_id]:
                        bot_last_sent_msg[user_id].tickle()
                        logger.info(f"已拍一拍机器人发送给 {user_id} 的消息")
                    else:
                        logger.warning(f"无法拍一拍机器人发送给 {user_id} 的消息，找不到最后发送的消息")
                except Exception as e:
                    logger.error(f"拍一拍机器人消息失败: {str(e)}")
                time.sleep(random.uniform(2.0, 3.0))  # 拍一拍后延迟
            elif action_type == 'recall':
                # 处理[recall] - 撤回机器人上一条消息
                try:
                    if bot_last_sent_msg and user_id in bot_last_sent_msg and bot_last_sent_msg[user_id]:
                        # 延时确保撤回最新消息
                        time.sleep(random.uniform(3.0, 5.0))
                        bot_last_sent_msg[user_id].select_option('撤回')
                        logger.info(f"已撤回机器人发送给 {user_id} 的上一条消息")
                        # 撤回后清除记录的消息对象，避免重复撤回
                        bot_last_sent_msg[user_id] = None
                    else:
                        logger.warning(f"无法撤回机器人发送给 {user_id} 的消息，找不到最后发送的消息")
                except Exception as e:
                    logger.error(f"撤回机器人消息失败: {str(e)}")
                time.sleep(random.uniform(2.0, 3.0))  # 撤回后延迟
            else:
                # 验证发送内容（只处理一次）
                content_clean = content.strip() if content else ''
                if not content_clean:
                    logger.error(f"尝试发送空内容给 {user_id}，已跳过")
                    continue
                if len(content_clean) <= 3 and content_clean.upper() in ['AV', 'A', 'V']:
                    logger.error(f"检测到异常内容 '{content_clean}'，拒绝发送给 {user_id}")
                    continue
                
                # 文本消息发送三次重试
                success = False
                for attempt in range(3):
                    try:
                        time.sleep(random.uniform(4.0, 6.0))
                        logger.info(f"[DEBUG] 准备发送内容给 {user_id}: {repr(content[:100])}")
                        time.sleep(0.15)  # 短暂延时，让微信窗口稳定
                        _record_bot_sent_text(user_id, content)
                        send_result = _wx_send_msg(user_id, content)
                        logger.info(f"[DEBUG] SendMsg返回结果: {send_result}, 内容长度: {len(content)}")
                        if send_result:
                            logger.info(f"分段回复 {idx+1}/{len(message_actions)} 给 {sender_name}: {content[:50]}...")
                            if ENABLE_MEMORY and not is_system_message:
                                log_ai_reply_to_memory(username, content)
                            success = True
                            break
                        else:
                            logger.warning(f"发送文本消息失败，尝试第 {attempt + 1} 次")
                    except Exception as e:
                        logger.warning(f"发送文本消息异常，尝试第 {attempt + 1} 次: {str(e)}")
                    
                    if attempt < 2:  # 不是最后一次尝试
                        time.sleep(0.5)  # 短暂等待后重试
                
                if not success:
                    logger.error(f"文本消息发送失败，已重试3次: {content[:50]}...")

            # 处理分段延迟（仅当下一动作为文本时计算）
            if idx < len(message_actions) - 1:
                next_action = message_actions[idx + 1]
                if action_type == 'text' and next_action[0] == 'text':
                    next_part_len = len(next_action[1])
                    base_delay = next_part_len * AVERAGE_TYPING_SPEED
                    random_delay = random.uniform(RANDOM_TYPING_SPEED_MIN, RANDOM_TYPING_SPEED_MAX)
                    total_delay = max(1.0, base_delay + random_delay)
                    time.sleep(total_delay)
                else:
                    # 表情包前后使用固定随机延迟
                    time.sleep(random.uniform(0.5, 1.5))

    except Exception as e:
        logger.error(f"向 {user_id} 发送回复失败: {str(e)}", exc_info=True)
    finally:
        is_sending_message = False

def split_message_with_context(text):
    """
    将消息文本分割为多个部分，处理换行符、转义字符、$符号和[tickle]/[tickle_self]/[recall]标记。
    处理文本中的换行符和转义字符，并根据配置决定是否分割。
    无论配置如何，都会以$作为分隔符分割消息。
    特别支持[tickle]、[tickle_self]和[recall]作为独立消息分隔。
    
    特别说明：
    - 每个$都会作为独立分隔符，所以"Hello$World$Python"会分成三部分
    - 连续的$$会产生空部分，这些会被自动跳过
    - [tickle]、[tickle_self]和[recall]会被分隔成独立的消息段
    """
    result_parts = []
    
    # 首先处理[tickle]、[tickle_self]和[recall]标记，将其分隔成独立部分
    # 使用正则表达式分割，保留分隔符
    tickle_pattern = r'(\[tickle\]|\[tickle_self\]|\[recall\])'
    tickle_parts = re.split(tickle_pattern, text)
    
    # 对每个tickle分割的部分进行处理
    for tickle_part in tickle_parts:
        if not tickle_part:
            continue
            
        # 如果是tickle或recall标记，直接添加为独立部分
        if tickle_part in ['[tickle]', '[tickle_self]', '[recall]']:
            result_parts.append(tickle_part)
            continue
        
        # 对于非tickle标记的部分，继续应用原有的分隔逻辑
        # 首先用$符号分割文本（无论SEPARATE_ROW_SYMBOLS设置如何）
        dollar_parts = re.split(r'\$', tickle_part)
        
        # 对每个由$分割的部分应用原有的分隔逻辑
        for dollar_part in dollar_parts:
            # 跳过空的部分（比如连续的$$之间没有内容的情况）
            if not dollar_part.strip():
                continue
                
            # 应用原有的分隔逻辑
            if SEPARATE_ROW_SYMBOLS:
                main_parts = re.split(r'(?:\\{3,}|\n)', dollar_part)
            else:
                main_parts = re.split(r'\\{3,}', dollar_part)
                
            for part in main_parts:
                part = part.strip()
                if not part:
                    continue
                segments = []
                last_end = 0
                for match in re.finditer(r'\\', part):
                    pos = match.start()
                    should_split_at_current_pos = False
                    advance_by = 1
                    if pos + 1 < len(part) and part[pos + 1] == 'n':
                        should_split_at_current_pos = True
                        advance_by = 2
                    else:
                        prev_char = part[pos - 1] if pos > 0 else ''
                        is_last_char_in_part = (pos == len(part) - 1)
                        next_char = ''
                        if not is_last_char_in_part:
                            next_char = part[pos + 1]
                        if not is_last_char_in_part and \
                           re.match(r'[a-zA-Z0-9]', next_char) and \
                           (re.match(r'[a-zA-Z0-9]', prev_char) if prev_char else True):
                            should_split_at_current_pos = True
                        else:
                            is_in_emoticon = False
                            i = pos - 1
                            while i >= 0 and i > pos - 10:
                                if part[i] in '({[（【｛':
                                    is_in_emoticon = True
                                    break
                                if part[i].isalnum() and i < pos - 1:
                                    break
                                i -= 1
                            if not is_last_char_in_part and not is_in_emoticon:
                                _found_forward_emoticon_char = False
                                j = pos + 1
                                while j < len(part) and j < pos + 10:
                                    if part[j] in ')}]）】｝':
                                        _found_forward_emoticon_char = True
                                        break
                                    if part[j].isalnum() and j > pos + 1:
                                        break
                                    j += 1
                                if _found_forward_emoticon_char:
                                    is_in_emoticon = True
                            if not is_in_emoticon:
                                should_split_at_current_pos = True
                    if should_split_at_current_pos:
                        segment_to_add = part[last_end:pos].strip()
                        if segment_to_add:
                            segments.append(segment_to_add)
                        last_end = pos + advance_by
                if last_end < len(part):
                    final_segment = part[last_end:].strip()
                    if final_segment:
                        segments.append(final_segment)
                if segments:
                    result_parts.extend(segments)
                elif not segments and part:
                    result_parts.append(part)
                
    return [p for p in result_parts if p]

def remove_timestamps(text):
    """
    移除文本中所有[YYYY-MM-DD (Weekday) HH:MM(:SS)]格式的时间戳
    支持四种格式：
    1. [YYYY-MM-DD Weekday HH:MM:SS] - 带星期和秒
    2. [YYYY-MM-DD Weekday HH:MM] - 带星期但没有秒
    3. [YYYY-MM-DD HH:MM:SS] - 带秒但没有星期
    4. [YYYY-MM-DD HH:MM] - 基本格式
    并自动清理因去除时间戳产生的多余空格
    """
    # 定义支持多种格式的时间戳正则模式
    timestamp_pattern = r'''
        \[                # 起始方括号
        \d{4}             # 年份：4位数字
        -(?:0[1-9]|1[0-2])  # 月份：01-12 (使用非捕获组)
        -(?:0[1-9]|[12]\d|3[01]) # 日期：01-31 (使用非捕获组)
        (?:\s[A-Za-z]+)?  # 可选的星期部分
        \s                # 日期与时间之间的空格
        (?:2[0-3]|[01]\d) # 小时：00-23
        :[0-5]\d          # 分钟：00-59
        (?::[0-5]\d)?     # 可选的秒数
        \]                # 匹配结束方括号  <--- 修正点
    '''
    # 替换时间戳为空格
    text_no_timestamps = re.sub(
        pattern = timestamp_pattern,
        repl = ' ',  # 统一替换为单个空格 (lambda m: ' ' 与 ' ' 等效)
        string = text,
        flags = re.X | re.M # re.X 等同于 re.VERBOSE
    )
    # 清理可能产生的连续空格，将其合并为单个空格
    cleaned_text = re.sub(r'[^\S\r\n]+', ' ', text_no_timestamps)
    # 最后统一清理首尾空格
    return cleaned_text.strip()

def remove_parentheses_and_content(text: str) -> str:
    """
    去除文本中中文括号、英文括号及其中的内容。
    同时去除因移除括号而可能产生的多余空格（例如，连续空格变单个，每行首尾空格去除）。
    不去除其它符号和换行符。
    """
    processed_text = re.sub(r"\(.*?\)|（.*?）", "", text, flags=re.DOTALL)
    processed_text = re.sub(r" {2,}", " ", processed_text)
    lines = processed_text.split('\n')
    stripped_lines = [line.strip(" ") for line in lines]
    processed_text = "\n".join(stripped_lines)
    return processed_text

def is_emoji_request(text: str) -> Optional[str]:
    """使用AI判断消息情绪并返回对应的表情文件夹名称"""
    try:
        # 概率判断
        if ENABLE_EMOJI_SENDING and random.randint(0, 100) > EMOJI_SENDING_PROBABILITY:
            logger.info(f"未触发表情请求（概率{EMOJI_SENDING_PROBABILITY}%）")
            return None
        
        # 获取emojis目录下的所有情绪分类文件夹
        emoji_categories = [d for d in os.listdir(EMOJI_DIR) 
                            if os.path.isdir(os.path.join(EMOJI_DIR, d))]
        
        if not emoji_categories:
            logger.warning("表情包目录下未找到有效情绪分类文件夹")
            return None

        # 构造AI提示词
        prompt = f"""请判断以下消息表达的情绪，并仅回复一个词语的情绪分类：
{text}
可选的分类有：{', '.join(emoji_categories)}。请直接回复分类名称，不要包含其他内容，注意大小写。若对话未包含明显情绪，请回复None。"""

        # 根据配置选择使用辅助模型或主模型
        if ENABLE_ASSISTANT_MODEL:
            response = get_assistant_response(prompt, "emoji_detection").strip()
            logger.info(f"辅助模型情绪识别结果: {response}")
        else:
            response = get_deepseek_response(prompt, "system", store_context=False).strip()
            logger.info(f"主模型情绪识别结果: {response}")
        
        # 清洗响应内容
        response = re.sub(r"[^\w\u4e00-\u9fff]", "", response)  # 移除非文字字符

        # 验证是否为有效分类
        if response in emoji_categories:
            return response
            
        # 尝试模糊匹配
        for category in emoji_categories:
            if category in response or response in category:
                return category
                
        logger.warning(f"未匹配到有效情绪分类，AI返回: {response}")
        return None

    except Exception as e:
        logger.error(f"情绪判断失败: {str(e)}")
        return None


def send_emoji(emotion: str) -> Optional[str]:
    """根据情绪类型发送对应表情包"""
    if not emotion:
        return None
        
    emoji_folder = os.path.join(EMOJI_DIR, emotion)
    
    try:
        # 获取文件夹中的所有表情文件
        emoji_files = [
            f for f in os.listdir(emoji_folder)
            if f.lower().endswith(('.png', '.jpg', '.jpeg', '.gif'))
        ]
        
        if not emoji_files:
            logger.warning(f"表情文件夹 {emotion} 为空")
            return None

        # 随机选择并返回表情路径
        selected_emoji = random.choice(emoji_files)
        return os.path.join(emoji_folder, selected_emoji)

    except FileNotFoundError:
        logger.error(f"表情文件夹不存在: {emoji_folder}")
    except Exception as e:
        logger.error(f"表情发送失败: {str(e)}")
    
    return None

def clean_up_temp_files ():
    """Remove only temporary files owned by this repository."""
    temp_dir = os.path.join(tempfile.gettempdir(), "wechatbot-native-captures")
    if os.path.isdir(temp_dir):
        shutil.rmtree(temp_dir, ignore_errors=True)

def is_quiet_time():
    current_time = datetime.now().time()
    if quiet_time_start <= quiet_time_end:
        return quiet_time_start <= current_time <= quiet_time_end
    else:
        return current_time >= quiet_time_start or current_time <= quiet_time_end

# 记忆管理功能
def sanitize_user_id_for_filename(user_id):
    """将user_id转换为安全的文件名，支持中文字符"""
    import re
    import string
    
    # 如果输入为空或None，返回默认值
    if not user_id:
        return "default_user"
    
    # 移除或替换危险字符，但保留中文字符
    # 危险字符：路径分隔符、控制字符、特殊符号等
    dangerous_chars = r'[<>:"/\\|?*\x00-\x1f\x7f]'
    safe_name = re.sub(dangerous_chars, '_', user_id)
    
    # 移除开头和结尾的空格和点
    safe_name = safe_name.strip(' .')
    
    # 确保不是Windows保留名称
    windows_reserved = {
        'CON', 'PRN', 'AUX', 'NUL',
        'COM1', 'COM2', 'COM3', 'COM4', 'COM5', 'COM6', 'COM7', 'COM8', 'COM9',
        'LPT1', 'LPT2', 'LPT3', 'LPT4', 'LPT5', 'LPT6', 'LPT7', 'LPT8', 'LPT9'
    }
    if safe_name.upper() in windows_reserved:
        safe_name = f"user_{safe_name}"
    
    # 如果结果为空，使用默认值
    if not safe_name:
        safe_name = "default_user"
    
    # 限制长度，避免文件名过长
    if len(safe_name) > 100:  # 保守的长度限制
        # 尝试保留中文字符的完整性
        safe_name = safe_name[:100]
        # 确保不在中文字符中间截断
        if len(safe_name.encode('utf-8')) > len(safe_name):
            # 有中文字符，更保守地截断
            safe_name = safe_name[:50]
    
    return safe_name

def get_core_memory_file_path(user_id):
    """获取核心记忆JSON文件的路径"""
    safe_user_id = sanitize_user_id_for_filename(user_id)
    prompt_name = prompt_mapping.get(user_id, user_id)
    safe_prompt_name = sanitize_user_id_for_filename(prompt_name)
    core_memory_dir = os.path.join(root_dir, CORE_MEMORY_DIR)
    os.makedirs(core_memory_dir, exist_ok=True)
    return os.path.join(core_memory_dir, f'{safe_user_id}_{safe_prompt_name}_core_memory.json')

def load_core_memory_from_json(user_id):
    """从JSON文件加载核心记忆"""
    memory_file = get_core_memory_file_path(user_id)
    memories = []
    try:
        if os.path.exists(memory_file):
            with open(memory_file, 'r', encoding='utf-8') as f:
                data = json.load(f)
                if isinstance(data, list):
                    memories = data
                    logger.debug(f"从JSON文件加载了 {len(memories)} 条核心记忆，用户: {user_id}")
                else:
                    logger.warning(f"核心记忆文件格式不正确，用户: {user_id}")
        else:
            logger.debug(f"核心记忆文件不存在，用户: {user_id}")
    except Exception as e:
        logger.error(f"加载核心记忆JSON文件失败，用户: {user_id}: {e}")
    return memories

def save_core_memory_to_json(user_id, memories):
    """将核心记忆保存到JSON文件"""
    memory_file = get_core_memory_file_path(user_id)
    temp_file = memory_file + '.tmp'
    try:
        with open(temp_file, 'w', encoding='utf-8') as f:
            json.dump(memories, f, ensure_ascii=False, indent=2)
        shutil.move(temp_file, memory_file)
        logger.info(f"成功保存 {len(memories)} 条核心记忆到JSON文件，用户: {user_id}")
    except Exception as e:
        logger.error(f"保存核心记忆JSON文件失败，用户: {user_id}: {e}")
        if os.path.exists(temp_file):
            try:
                os.remove(temp_file)
            except OSError:
                pass

def add_memory_to_json(user_id, timestamp, summary, importance):
    """向JSON文件添加一条新记忆"""
    memories = load_core_memory_from_json(user_id)
    new_memory = {
        "timestamp": timestamp,
        "summary": summary,
        "importance": importance
    }
    memories.append(new_memory)
    
    # 如果超出最大数量，进行淘汰
    if len(memories) > MAX_MEMORY_NUMBER:
        memories = cleanup_json_memories(memories)
    
    save_core_memory_to_json(user_id, memories)

def cleanup_json_memories(memories):
    """对JSON格式的记忆进行淘汰处理"""
    if len(memories) <= MAX_MEMORY_NUMBER:
        return memories
    
    now = datetime.now()
    memory_scores = []
    
    for memory in memories:
        try:
            timestamp = memory.get('timestamp', '')
            importance = memory.get('importance', 3)
            
            # 尝试解析时间戳
            parsed_time = None
            formats = [
                "%Y-%m-%d %A %H:%M:%S",
                "%Y-%m-%d %A %H:%M",
                "%Y-%m-%d %H:%M:%S",
                "%Y-%m-%d %H:%M"
            ]
            
            for fmt in formats:
                try:
                    parsed_time = datetime.strptime(timestamp, fmt)
                    break
                except ValueError:
                    continue
            
            if parsed_time:
                time_diff = (now - parsed_time).total_seconds()
            else:
                logger.warning(f"无法解析JSON记忆时间戳: {timestamp}")
                time_diff = 0
            
            # 计算评分：0.6 * 重要度 - 0.4 * (时间差小时数)
            score = 0.6 * importance - 0.4 * (time_diff / 3600)
            memory_scores.append(score)
            
        except Exception as e:
            logger.warning(f"处理JSON记忆项时出错: {e}")
            memory_scores.append(0)  # 默认分数
    
    # 获取保留索引（按分数降序，时间升序）
    sorted_indices = sorted(range(len(memory_scores)), 
                          key=lambda k: (-memory_scores[k], memories[k].get('timestamp', '')))
    keep_indices = set(sorted_indices[:MAX_MEMORY_NUMBER])
    
    # 保留高分记忆
    cleaned_memories = [memories[i] for i in sorted(keep_indices)]
    logger.info(f"JSON记忆淘汰：从 {len(memories)} 条清理为 {len(cleaned_memories)} 条")
    
    return cleaned_memories

def format_json_memories_for_prompt(memories):
    """将JSON格式的记忆转换为prompt格式"""
    if not memories:
        return ""
    
    formatted_lines = []
    for memory in memories:
        timestamp = memory.get('timestamp', '')
        summary = memory.get('summary', '')
        importance = memory.get('importance', 3)
        
        formatted_lines.append(f"""## 记忆片段 [{timestamp}]
**重要度**: {importance}
**摘要**: {summary}

""")
    
    return ''.join(formatted_lines)

def append_to_memory_section(user_id, content):
    """将内容追加到用户prompt文件的记忆部分"""
    try:
        prompts_dir = os.path.join(root_dir, 'prompts')
        # 注意：这里应该使用prompt_name而不是user_id作为文件名
        prompt_name = prompt_mapping.get(user_id, user_id)
        safe_prompt_name = sanitize_user_id_for_filename(prompt_name)
        user_file = os.path.join(prompts_dir, f'{safe_prompt_name}.md')
        
        # 确保用户文件存在
        if not os.path.exists(user_file):
            raise FileNotFoundError(f"用户文件 {safe_prompt_name}.md 不存在")

        # 读取并处理文件内容
        with open(user_file, 'r+', encoding='utf-8') as file:
            lines = file.readlines()
            
            # 查找记忆插入点
            memory_marker = "开始更新："
            insert_index = next((i for i, line in enumerate(lines) if memory_marker in line), -1)

            # 如果没有找到标记，追加到文件末尾
            if (insert_index == -1):
                insert_index = len(lines)
                lines.append(f"\n{memory_marker}\n")
                logger.info(f"在用户文件 {user_id}.md 中添加记忆标记")

            # 插入记忆内容
            current_date = datetime.now().strftime("%Y-%m-%d")
            new_content = f"\n### {current_date}\n{content}\n"

            # 写入更新内容
            lines.insert(insert_index + 1, new_content)
            file.seek(0)
            file.writelines(lines)
            file.truncate()

    except PermissionError as pe:
        logger.error(f"文件权限拒绝: {pe} (尝试访问 {user_file})")
    except IOError as ioe:
        logger.error(f"文件读写错误: {ioe} (路径: {os.path.abspath(user_file)})")
    except Exception as e:
        logger.error(f"记忆存储失败: {str(e)}", exc_info=True)
        raise  # 重新抛出异常供上层处理
    except FileNotFoundError as e:
        logger.error(f"文件未找到: {str(e)}")
        raise

def summarize_and_save(user_id, skip_check=False):
    """总结聊天记录并存储记忆
    
    Args:
        user_id: 用户ID
        skip_check: 是否跳过记忆条目数量检查，用于手动触发的总结命令
    """
    log_file = None
    temp_file = None
    backup_file = None
    try:
        # --- 前置检查 ---
        prompt_name = prompt_mapping.get(user_id, user_id)  # 获取配置的prompt名
        safe_user_id = sanitize_user_id_for_filename(user_id)
        safe_prompt_name = sanitize_user_id_for_filename(prompt_name)
        log_file = os.path.join(root_dir, MEMORY_TEMP_DIR, f'{safe_user_id}_{safe_prompt_name}_log.txt')
        if not os.path.exists(log_file):
            logger.warning(f"日志文件不存在: {log_file}")
            return
        if os.path.getsize(log_file) == 0:
            logger.info(f"空日志文件: {log_file}")
            return

        # --- 读取日志 (增强编码处理) ---
        logs = []
        try:
            with open(log_file, 'r', encoding='utf-8') as f:
                logs = [line.strip() for line in f if line.strip()]
        except UnicodeDecodeError as e:
            logger.warning(f"UTF-8解码失败，尝试其他编码格式: {log_file}, 错误: {e}")
            # 尝试常见的编码格式
            for encoding in ['gbk', 'gb2312', 'latin-1', 'cp1252']:
                try:
                    with open(log_file, 'r', encoding=encoding) as f:
                        logs = [line.strip() for line in f if line.strip()]
                    logger.info(f"成功使用 {encoding} 编码读取文件: {log_file}")
                    # 重新以UTF-8编码保存文件
                    with open(log_file, 'w', encoding='utf-8') as f:
                        for log in logs:
                            f.write(log + '\n')
                    logger.info(f"已将文件重新转换为UTF-8编码: {log_file}")
                    break
                except (UnicodeDecodeError, Exception):
                    continue
            else:
                # 所有编码都失败，创建备份并重置文件
                backup_log_file = f"{log_file}.corrupted_{int(time.time())}"
                try:
                    shutil.copy(log_file, backup_log_file)
                    logger.error(f"无法解码日志文件，已备份到: {backup_log_file}")
                except Exception as backup_err:
                    logger.error(f"备份损坏文件失败: {backup_err}")
                
                # 重置为空文件
                with open(log_file, 'w', encoding='utf-8') as f:
                    f.write("")
                logger.warning(f"已重置损坏的日志文件: {log_file}")
                return
        except Exception as e:
            logger.error(f"读取日志文件时发生未知错误: {log_file}, 错误: {e}")
            return
            
        # 修改检查条件：仅检查是否达到最小处理阈值（除非跳过检查）
        if not skip_check and len(logs) < MAX_MESSAGE_LOG_ENTRIES:
            logger.info(f"日志条目不足（{len(logs)}条），未触发记忆总结。")
            return

        # --- 生成总结 ---
        # 修改为使用全部日志内容
        full_logs = '\n'.join(logs)  # 变量名改为更明确的full_logs
        summary_prompt = f"请以{prompt_name}的视角，用中文总结与{user_id}的对话，提取重要信息总结为一段话作为记忆片段（直接回复一段话）：\n{full_logs}"
        
        # 根据配置选择使用辅助模型或主模型进行记忆总结
        if USE_ASSISTANT_FOR_MEMORY_SUMMARY and ENABLE_ASSISTANT_MODEL:
            logger.info(f"使用辅助模型为用户 {user_id} 生成记忆总结")
            summary = get_assistant_response(summary_prompt, "memory_summary", is_summary=True)
        else:
            logger.info(f"使用主模型为用户 {user_id} 生成记忆总结")
            summary = get_deepseek_response(summary_prompt, "system", store_context=False, is_summary=True)

        # 添加清洗，匹配可能存在的**重要度**或**摘要**字段以及##记忆片段 [%Y-%m-%d %A %H:%M]或[%Y-%m-%d %H:%M]或[%Y-%m-%d %H:%M:%S]或[%Y-%m-%d %A %H:%M:%S]格式的时间戳
        summary = re.sub(
            r'\*{0,2}(重要度|摘要)\*{0,2}[\s:]*\d*[\.]?\d*[\s\\]*|## 记忆片段 \[\d{4}-\d{2}-\d{2}( [A-Za-z]+)? \d{2}:\d{2}(:\d{2})?\]',
            '',
            summary,
            flags=re.MULTILINE
        ).strip()

        # --- 评估重要性 ---
        importance_prompt = f"为以下记忆的重要性评分（1-5，直接回复数字）：\n{summary}"
        
        # 根据配置选择使用辅助模型或主模型进行重要性评估
        if USE_ASSISTANT_FOR_MEMORY_SUMMARY and ENABLE_ASSISTANT_MODEL:
            logger.info(f"使用辅助模型为用户 {user_id} 进行重要性评估")
            importance_response = get_assistant_response(importance_prompt, "memory_importance", is_summary=True)
        else:
            logger.info(f"使用主模型为用户 {user_id} 进行重要性评估")
            importance_response = get_deepseek_response(importance_prompt, "system", store_context=False, is_summary=True)
        
        # 强化重要性提取逻辑
        importance_match = re.search(r'[1-5]', importance_response)
        if importance_match:
            importance = min(max(int(importance_match.group()), 1), 5)  # 确保1-5范围
        else:
            importance = 3  # 默认值
            logger.warning(f"无法解析重要性评分，使用默认值3。原始响应：{importance_response}")

        # --- 存储记忆 ---
        current_time = datetime.now().strftime("%Y-%m-%d %A %H:%M")
        
        # 根据配置选择存储方式
        if get_dynamic_config('SAVE_MEMORY_TO_SEPARATE_FILE', SAVE_MEMORY_TO_SEPARATE_FILE):
            # 保存到JSON文件
            logger.info(f"将记忆保存到JSON文件，用户: {user_id}")
            add_memory_to_json(user_id, current_time, summary, importance)
        else:
            # 保存到prompt文件
            logger.info(f"将记忆保存到prompt文件，用户: {user_id}")
            # 修正1：增加末尾换行
            memory_entry = f"""## 记忆片段 [{current_time}]
**重要度**: {importance}
**摘要**: {summary}

"""  # 注意这里有两个换行

            prompt_name = prompt_mapping.get(user_id, user_id)
            prompts_dir = os.path.join(root_dir, 'prompts')
            os.makedirs(prompts_dir, exist_ok=True)

            user_prompt_file = os.path.join(prompts_dir, f'{prompt_name}.md')
            temp_file = f"{user_prompt_file}.tmp"
            backup_file = f"{user_prompt_file}.bak"

            try:
                with open(temp_file, 'w', encoding='utf-8') as f:
                    if os.path.exists(user_prompt_file):
                        with open(user_prompt_file, 'r', encoding='utf-8') as src:
                            f.write(src.read().rstrip() + '\n\n')  # 修正2：规范化原有内容结尾
                
                    # 写入预格式化的内容
                    f.write(memory_entry)  # 不再重复生成字段

                # 步骤2：备份原文件
                if os.path.exists(user_prompt_file):
                    shutil.copyfile(user_prompt_file, backup_file)

                # 步骤3：替换文件
                shutil.move(temp_file, user_prompt_file)

            except Exception as e:
                # 异常恢复流程
                if os.path.exists(backup_file):
                    shutil.move(backup_file, user_prompt_file)
                raise

        # --- 清理日志 ---
        with open(log_file, 'w', encoding='utf-8') as f:
            f.truncate()

    except Exception as e:
        logger.error(f"记忆保存失败: {str(e)}", exc_info=True)
    finally:
        # 清理临时文件
        for f in [temp_file, backup_file]:
            if f and os.path.exists(f):
                try:
                    os.remove(f)
                except Exception as e:
                    logger.error(f"清理临时文件失败: {str(e)}")

def memory_manager():
    """记忆管理定时任务"""
    while True:
        try:
            # 检查所有监听用户
            for user in user_names:
                prompt_name = prompt_mapping.get(user, user)  # 获取配置的prompt名
                log_file = os.path.join(root_dir, MEMORY_TEMP_DIR, f'{user}_{prompt_name}_log.txt')
                
                try:
                    # 根据配置调用对应的记忆容量管理函数
                    manage_user_memory_capacity(user)
                except UnicodeDecodeError as ude:
                    logger.error(f"用户 {user} 的记忆文件编码异常: {str(ude)}")
                    logger.info(f"跳过用户 {user} 的内存管理，等待下一轮检查")
                    continue
                except Exception as e:
                    logger.error(f"用户 {user} 内存管理失败: {str(e)}")
                    continue

                if os.path.exists(log_file):
                    try:
                        # 增强编码处理的行数统计
                        line_count = 0
                        try:
                            with open(log_file, 'r', encoding='utf-8') as f:
                                line_count = sum(1 for _ in f)
                        except UnicodeDecodeError as ude:
                            logger.warning(f"UTF-8解码失败，尝试其他编码统计行数: {log_file}, 错误: {ude}")
                            # 尝试用其他编码统计行数
                            for encoding in ['gbk', 'gb2312', 'latin-1', 'cp1252']:
                                try:
                                    with open(log_file, 'r', encoding=encoding) as f:
                                        line_count = sum(1 for _ in f)
                                    logger.info(f"成功使用 {encoding} 编码统计行数: {log_file}")
                                    break
                                except (UnicodeDecodeError, Exception):
                                    continue
                            else:
                                # 所有编码都失败，跳过这个用户
                                logger.error(f"无法统计日志文件行数，跳过用户 {user}: {log_file}")
                                continue
                                
                        if line_count >= MAX_MESSAGE_LOG_ENTRIES:
                            summarize_and_save(user)
                    except Exception as file_err:
                        logger.error(f"处理用户 {user} 的日志文件时出错: {file_err}")
                        continue
    
        except Exception as e:
            logger.error(f"记忆管理异常: {str(e)}")
        finally:
            time.sleep(60)  # 每分钟检查一次

def manage_memory_capacity(user_file):
    """记忆淘汰机制 - 处理prompt文件中的记忆清理"""
    # 允许重要度缺失（使用可选捕获组）
    MEMORY_SEGMENT_PATTERN = r'## 记忆片段 \[(.*?)\]\n(?:\*{2}重要度\*{2}: (\d*)\n)?\*{2}摘要\*{2}:(.*?)(?=\n## 记忆片段 |\Z)'
    try:
        # 增强编码处理的文件读取
        content = None
        try:
            with open(user_file, 'r', encoding='utf-8') as f:
                content = f.read()
        except UnicodeDecodeError as e:
            logger.warning(f"UTF-8解码失败，尝试其他编码格式: {user_file}, 错误: {e}")
            # 尝试常见的编码格式
            for encoding in ['gbk', 'gb2312', 'latin-1', 'cp1252']:
                try:
                    with open(user_file, 'r', encoding=encoding) as f:
                        content = f.read()
                    logger.info(f"成功使用 {encoding} 编码读取用户文件: {user_file}")
                    # 重新以UTF-8编码保存文件
                    backup_file = f"{user_file}.bak_{int(time.time())}"
                    try:
                        shutil.copy(user_file, backup_file)
                        with open(user_file, 'w', encoding='utf-8') as f:
                            f.write(content)
                        logger.info(f"已将用户文件重新转换为UTF-8编码: {user_file} (备份: {backup_file})")
                    except Exception as save_err:
                        logger.error(f"重新保存用户文件失败: {save_err}")
                    break
                except (UnicodeDecodeError, Exception):
                    continue
            else:
                # 所有编码都失败
                backup_file = f"{user_file}.corrupted_{int(time.time())}"
                try:
                    shutil.copy(user_file, backup_file)
                    logger.error(f"无法解码用户文件，已备份到: {backup_file}")
                except Exception as backup_err:
                    logger.error(f"备份损坏用户文件失败: {backup_err}")
                logger.error(f"用户文件编码损坏，跳过记忆管理: {user_file}")
                return
        
        if content is None:
            logger.error(f"无法读取用户文件内容: {user_file}")
            return
        
        # 解析记忆片段
        segments = re.findall(MEMORY_SEGMENT_PATTERN, content, re.DOTALL)
        if len(segments) <= MAX_MEMORY_NUMBER:
            return

        # 构建评分体系
        now = datetime.now()
        memory_scores = []
        for timestamp, importance, _ in segments:
            try:
                # 尝试多种时间格式，支持新旧格式
                formats = [
                    "%Y-%m-%d %A %H:%M:%S",  # 新格式，带星期和秒
                    "%Y-%m-%d %A %H:%M",     # 新格式，带星期但没有秒
                    "%Y-%m-%d %H:%M:%S",     # 带秒但没有星期
                    "%Y-%m-%d %H:%M"         # 原始格式
                ]
                
                parsed_time = None
                for fmt in formats:
                    try:
                        parsed_time = datetime.strptime(timestamp, fmt)
                        break
                    except ValueError:
                        continue
                
                if parsed_time:
                    time_diff = (now - parsed_time).total_seconds()
                else:
                    # 如果所有格式都解析失败
                    logger.warning(f"无法解析时间戳: {timestamp}")
                    time_diff = 0
            except Exception as e:
                logger.warning(f"时间戳解析错误: {str(e)}")
                time_diff = 0
                
            # 处理重要度缺失，默认值为3
            importance_value = int(importance) if importance else 3
            score = 0.6 * importance_value - 0.4 * (time_diff / 3600)
            memory_scores.append(score)

        # 获取保留索引
        sorted_indices = sorted(range(len(memory_scores)),
                              key=lambda k: (-memory_scores[k], segments[k][0]))
        keep_indices = set(sorted_indices[:MAX_MEMORY_NUMBER])

        # 重建内容
        memory_blocks = re.split(r'(?=## 记忆片段 \[)', content)
        new_content = []
        
        # 解析时处理缺失值
        for idx, block in enumerate(memory_blocks):
            if idx == 0:
                new_content.append(block)
                continue
            try:
                # 显式关联 memory_blocks 与 segments 的索引
                segment_idx = idx - 1
                if segment_idx < len(segments) and segment_idx in keep_indices:
                    new_content.append(block)
            except Exception as e:
                logger.warning(f"跳过无效记忆块: {str(e)}")
                continue

        # 原子写入
        with open(f"{user_file}.tmp", 'w', encoding='utf-8') as f:
            f.write(''.join(new_content).strip())
        
        shutil.move(f"{user_file}.tmp", user_file)
        logger.info(f"成功清理prompt文件中的记忆")

    except Exception as e:
        logger.error(f"记忆整理失败: {str(e)}")

def manage_core_memory_capacity(user_id):
    """管理JSON文件中的核心记忆容量"""
    try:
        memories = load_core_memory_from_json(user_id)
        if len(memories) > MAX_MEMORY_NUMBER:
            logger.info(f"用户 {user_id} 的JSON记忆超过容量限制，开始清理")
            cleaned_memories = cleanup_json_memories(memories)
            save_core_memory_to_json(user_id, cleaned_memories)
            logger.info(f"用户 {user_id} 的JSON记忆清理完成")
    except Exception as e:
        logger.error(f"管理用户 {user_id} 的JSON记忆容量失败: {e}")

def manage_user_memory_capacity(user):
    """根据配置管理用户的记忆容量（prompt文件或JSON文件）"""
    try:
        if get_dynamic_config('SAVE_MEMORY_TO_SEPARATE_FILE', SAVE_MEMORY_TO_SEPARATE_FILE):
            # 清理JSON文件中的记忆
            manage_core_memory_capacity(user)
        else:
            # 清理prompt文件中的记忆
            prompt_name = prompt_mapping.get(user, user)
            user_prompt_file = os.path.join(root_dir, 'prompts', f'{prompt_name}.md')
            manage_memory_capacity(user_prompt_file)
    except Exception as e:
        logger.error(f"管理用户 {user} 记忆容量失败: {e}")

def clear_memory_temp_files(user_id):
    """清除指定用户的Memory_Temp文件"""
    try:
        logger.warning(f"已开启自动清除Memory_Temp文件功能，尝试清除用户 {user_id} 的Memory_Temp文件")
        prompt_name = prompt_mapping.get(user_id, user_id)
        safe_user_id = sanitize_user_id_for_filename(user_id)
        safe_prompt_name = sanitize_user_id_for_filename(prompt_name)
        log_file = os.path.join(root_dir, MEMORY_TEMP_DIR, f'{safe_user_id}_{safe_prompt_name}_log.txt')
        if os.path.exists(log_file):
            os.remove(log_file)
            logger.warning(f"已清除用户 {user_id} 的Memory_Temp文件: {log_file}")
    except Exception as e:
        logger.error(f"清除Memory_Temp文件失败: {str(e)}")

def clear_chat_context(user_id):
    """清除指定用户的聊天上下文"""
    logger.info(f"已开启自动清除上下文功能，尝试清除用户 {user_id} 的聊天上下文")
    try:
        with queue_lock:
            if user_id in chat_contexts:
                del chat_contexts[user_id]
                save_chat_contexts()
                logger.warning(f"已清除用户 {user_id} 的聊天上下文")
    except Exception as e:
        logger.error(f"清除聊天上下文失败: {str(e)}")

def send_error_reply(user_id, error_description_for_ai, fallback_message, error_context_log=""):
    """
    生成并发送符合人设的错误回复。
    Args:
        user_id (str): 目标用户ID。
        error_description_for_ai (str): 给AI的提示，描述错误情况，要求其生成用户回复。
        fallback_message (str): 如果AI生成失败，使用的备用消息。
        error_context_log (str): 用于日志记录的错误上下文描述。
    """
    logger.warning(f"准备为用户 {user_id} 发送错误提示: {error_context_log}")
    try:
        # 调用AI生成符合人设的错误消息
        ai_error_reply = get_deepseek_response(error_description_for_ai, user_id=user_id, store_context=True)
        logger.info(f"AI生成的错误回复: {ai_error_reply[:100]}...")
        # 使用send_reply发送AI生成的回复
        send_reply(user_id, user_id, user_id, f"[错误处理: {error_context_log}]", ai_error_reply)
    except Exception as ai_err:
        logger.error(f"调用AI生成错误回复失败 ({error_context_log}): {ai_err}. 使用备用消息。")
        try:
            # AI失败，使用备用消息通过send_reply发送
            send_reply(user_id, user_id, user_id, f"[错误处理备用: {error_context_log}]", fallback_message, is_system_message=True)
        except Exception as send_fallback_err:
            # 如果连send_reply都失败了，记录严重错误
            logger.critical(f"发送备用错误消息也失败 ({error_context_log}): {send_fallback_err}")

def try_parse_and_set_reminder(message_content, user_id):
    """
    尝试解析消息内容，区分短期一次性、长期一次性、重复提醒。
    使用 AI 进行分类和信息提取，然后设置短期定时器或保存到文件。
    如果成功设置了任一类型的提醒，返回 True，否则返回 False。
    """
    global next_timer_id # 引用全局变量，用于生成短期一次性提醒的ID
    logger.debug(f"尝试为用户 {user_id} 解析提醒请求 (需要识别类型和时长): '{message_content}'")

    try:
        # --- 1. 获取当前时间，准备给 AI 的上下文信息 ---
        now = dt.datetime.now()
        # AI 需要知道当前完整日期时间来计算目标时间
        current_datetime_str_for_ai = now.strftime("%Y-%m-%d %A %H:%M:%S")
        logger.debug(f"当前时间: {current_datetime_str_for_ai} (用于AI分析)")

        # --- 2. 构建新的 AI 提示，要求 AI 分类并提取信息 ---
        # --- 更新: 增加短期/长期一次性提醒的区分 ---
        parsing_prompt = f"""
请分析用户的提醒或定时请求。
当前时间是: {current_datetime_str_for_ai}.
用户的请求是: "{message_content}"

请判断这个请求属于以下哪种类型，并计算相关时间：
A) **重复性每日提醒**：例如 "每天早上8点叫我起床", "提醒我每天晚上10点睡觉"。
B) **一次性提醒 (延迟 > 10分钟 / 600秒)**：例如 "1小时后提醒我", "今天下午3点开会", "明天早上叫我"。
C) **一次性提醒 (延迟 <= 10分钟 / 600秒)**：例如 "5分钟后提醒我", "提醒我600秒后喝水"。
D) **非提醒请求**：例如 "今天天气怎么样?", "取消提醒"。

根据判断结果，请严格按照以下格式输出：
- 如果是 A (重复每日提醒): 返回 JSON 对象 `{{"type": "recurring", "time_str": "HH:MM", "message": "提醒的具体内容"}}`。 `time_str` 必须是 24 小时制的 HH:MM 格式。
- 如果是 B (长期一次性提醒): 返回 JSON 对象 `{{"type": "one-off-long", "target_datetime_str": "YYYY-MM-DD HH:MM", "message": "提醒的具体内容"}}`。 `target_datetime_str` 必须是计算出的未来目标时间的 YYYY-MM-DD HH:MM 格式。
- 如果是 C (短期一次性提醒): 返回 JSON 对象 `{{"type": "one-off-short", "delay_seconds": number, "message": "提醒的具体内容"}}`。 `delay_seconds` 必须是从现在开始计算的、小于等于 600 的正整数总秒数。
- 如果是 D (非提醒): 请直接返回字面单词 `null`。

请看以下例子 (假设当前时间是 2024-05-29 星期三 10:00:00):
1. "每天早上8点叫我起床" -> `{{"type": "recurring", "time_str": "08:00", "message": "叫我起床"}}`
2. "提醒我30分钟后喝水" -> `{{"type": "one-off-long", "target_datetime_str": "2024-05-29 10:30", "message": "喝水"}}` (超过10分钟)
3. "下午2点提醒我开会" -> `{{"type": "one-off-long", "target_datetime_str": "2024-05-29 14:00", "message": "开会"}}`
4. "明天早上7点叫我起床" -> `{{"type": "one-off-long", "target_datetime_str": "2024-05-30 07:00", "message": "叫我起床"}}`
5. "提醒我5分钟后站起来活动" -> `{{"type": "one-off-short", "delay_seconds": 300, "message": "站起来活动"}}` (小于等于10分钟)
6. "10分钟后叫我" -> `{{"type": "one-off-short", "delay_seconds": 600, "message": "叫我"}}` (等于10分钟)
7. "今天怎么样?" -> `null`

请务必严格遵守输出格式，只返回指定的 JSON 对象或 `null`，不要添加任何解释性文字。
"""
        # --- 3. 调用 AI 进行解析和分类 ---
        # 根据配置选择使用辅助模型或主模型
        if ENABLE_ASSISTANT_MODEL:
            logger.info(f"向辅助模型发送提醒解析请求（区分时长），用户: {user_id}，内容: '{message_content}'")
            ai_raw_response = get_assistant_response(parsing_prompt, "reminder_parser_classifier_v2_" + user_id)
            logger.debug(f"辅助模型提醒解析原始响应 (分类器 v2): {ai_raw_response}")
        else:
            logger.info(f"向主模型发送提醒解析请求（区分时长），用户: {user_id}，内容: '{message_content}'")
            ai_raw_response = get_deepseek_response(parsing_prompt, user_id="reminder_parser_classifier_v2_" + user_id, store_context=False)
            logger.debug(f"主模型提醒解析原始响应 (分类器 v2): {ai_raw_response}")

        # 使用新的清理函数处理AI的原始响应
        cleaned_ai_output_str = extract_last_json_or_null(ai_raw_response)
        logger.debug(f"AI响应清理并提取后内容: '{cleaned_ai_output_str}'")
        response = cleaned_ai_output_str

        # --- 4. 解析 AI 的响应 ---
        # 修改判断条件，使用清理后的结果
        if cleaned_ai_output_str is None or cleaned_ai_output_str == "null": # "null" 是AI明确表示非提醒的方式
            logger.info(f"AI 未在用户 '{user_id}' 的消息中检测到有效的提醒请求 (清理后结果为 None 或 'null')。原始AI响应: '{ai_raw_response}'")
            return False
        
        try:
            response_cleaned = re.sub(r"```json\n?|\n?```", "", response).strip()
            reminder_data = json.loads(response_cleaned)
            logger.debug(f"解析后的JSON数据 (分类器 v2): {reminder_data}")

            reminder_type = reminder_data.get("type")
            reminder_msg = str(reminder_data.get("message", "")).strip()

            # --- 5. 验证共享数据（提醒内容不能为空）---
            if not reminder_msg:
                logger.warning(f"从AI解析得到的提醒消息为空。用户: {user_id}, 数据: {reminder_data}")
                error_prompt = f"用户尝试设置提醒，但似乎没有说明要提醒的具体内容（用户的原始请求可能是 '{message_content}'）。请用你的语气向用户解释需要提供提醒内容，并鼓励他们再说一次。"
                fallback = "嗯... 光设置时间还不行哦，得告诉我你要我提醒你做什么事呀？"
                send_error_reply(user_id, error_prompt, fallback, "提醒内容为空")
                return False

            # --- 6. 根据 AI 判断的类型分别处理 ---

            # --- 6a. 短期一次性提醒 (<= 10分钟) ---
            if reminder_type == "one-off-short":
                try:
                    delay_seconds = int(reminder_data['delay_seconds'])
                    if not (0 < delay_seconds <= 600): # 验证延迟在 (0, 600] 秒之间
                         logger.warning(f"AI 返回的 'one-off-short' 延迟时间无效: {delay_seconds} 秒 (应 > 0 且 <= 600)。用户: {user_id}, 数据: {reminder_data}")
                         error_prompt = f"用户想设置一个短期提醒（原始请求 '{message_content}'），但我计算出的时间 ({delay_seconds}秒) 不在10分钟内或已过去。请用你的语气告诉用户这个时间有点问题，建议他们检查一下或换个说法。"
                         fallback = "哎呀，这个短期提醒的时间好像有点不对劲（要么超过10分钟，要么已经过去了），能麻烦你再说一次吗？"
                         send_error_reply(user_id, error_prompt, fallback, "短期延迟时间无效")
                         return False
                except (KeyError, ValueError, TypeError) as val_e:
                     logger.error(f"解析AI返回的 'one-off-short' 提醒数据失败。用户: {user_id}, 数据: {reminder_data}, 错误: {val_e}")
                     error_prompt = f"用户想设置短期提醒（原始请求 '{message_content}'），但我没理解好时间({type(val_e).__name__})。请用你的语气抱歉地告诉用户没听懂，并请他们换种方式说，比如'5分钟后提醒我...'"
                     fallback = "抱歉呀，我好像没太明白你的时间意思，设置短期提醒失败了。能麻烦你换种方式再说一遍吗？比如 '5分钟后提醒我...'"
                     send_error_reply(user_id, error_prompt, fallback, f"One-off-short数据解析失败 ({type(val_e).__name__})")
                     return False

                # 设置 threading.Timer 定时器
                target_dt = now + dt.timedelta(seconds=delay_seconds)
                confirmation_time_str = target_dt.strftime('%Y-%m-%d %H:%M:%S')
                delay_str_approx = format_delay_approx(delay_seconds, target_dt)

                logger.info(f"准备为用户 {user_id} 设置【短期一次性】提醒 (<=10min)，计划触发时间: {confirmation_time_str} (延迟 {delay_seconds:.2f} 秒)，内容: '{reminder_msg}'")

                with timer_lock:
                    timer_id = next_timer_id
                    next_timer_id += 1
                    timer_key = (user_id, timer_id)
                    timer = Timer(float(delay_seconds), trigger_reminder, args=[user_id, timer_id, reminder_msg])
                    active_timers[timer_key] = timer
                    timer.start()
                    logger.info(f"【短期一次性】提醒定时器 (ID: {timer_id}) 已为用户 {user_id} 成功启动。")

                log_original_message_to_memory(user_id, message_content) # 记录原始请求

                confirmation_prompt = f"""用户刚才的请求是："{message_content}"。
根据这个请求，你已经成功将一个【短期一次性】提醒（10分钟内）安排在 {confirmation_time_str} (也就是 {delay_str_approx}) 触发。
提醒的核心内容是：'{reminder_msg}'。
请你用自然、友好的语气回复用户，告诉他这个【短期】提醒已经设置好了，确认时间和提醒内容。"""
                send_confirmation_reply(user_id, confirmation_prompt, f"[短期一次性提醒已设置: {reminder_msg}]", f"收到！【短期提醒】设置好啦，我会在 {delay_str_approx} ({target_dt.strftime('%H:%M')}) 提醒你：{reminder_msg}")
                return True

            # --- 6b. 长期一次性提醒 (> 10分钟) ---
            elif reminder_type == "one-off-long":
                try:
                    target_datetime_str = reminder_data['target_datetime_str']
                    # 在本地再次验证时间格式是否为 YYYY-MM-DD HH:MM
                    target_dt = datetime.strptime(target_datetime_str, '%Y-%m-%d %H:%M')
                    # 验证时间是否在未来
                    if target_dt <= now:
                        logger.warning(f"AI 返回的 'one-off-long' 目标时间无效: {target_datetime_str} (已过去或就是现在)。用户: {user_id}, 数据: {reminder_data}")
                        error_prompt = f"用户想设置一个提醒（原始请求 '{message_content}'），但我计算出的目标时间 ({target_datetime_str}) 好像是过去或就是现在了。请用你的语气告诉用户这个时间点无法设置，建议他们指定一个未来的时间。"
                        fallback = "哎呀，这个时间点 ({target_dt.strftime('%m月%d日 %H:%M')}) 好像已经过去了或就是现在啦，没办法设置过去的提醒哦。要不试试说一个未来的时间？"
                        send_error_reply(user_id, error_prompt, fallback, "长期目标时间无效")
                        return False
                except (KeyError, ValueError, TypeError) as val_e:
                    logger.error(f"解析AI返回的 'one-off-long' 提醒数据失败。用户: {user_id}, 数据: {reminder_data}, 错误: {val_e}")
                    error_prompt = f"用户想设置一个较远时间的提醒（原始请求 '{message_content}'），但我没理解好目标时间 ({type(val_e).__name__})。请用你的语气抱歉地告诉用户没听懂，并请他们用明确的日期和时间再说，比如'明天下午3点'或'2024-06-15 10:00'。"
                    fallback = "抱歉呀，我好像没太明白你说的那个未来的时间点，设置提醒失败了。能麻烦你说得更清楚一点吗？比如 '明天下午3点' 或者 '6月15号上午10点' 这样。"
                    send_error_reply(user_id, error_prompt, fallback, f"One-off-long数据解析失败 ({type(val_e).__name__})")
                    return False

                logger.info(f"准备为用户 {user_id} 添加【长期一次性】提醒 (>10min)，目标时间: {target_datetime_str}，内容: '{reminder_msg}'")

                # 创建要存储的提醒信息字典 (包含类型)
                new_reminder = {
                    "reminder_type": "one-off", # 在存储时统一用 'one-off'
                    "user_id": user_id,
                    "target_datetime_str": target_datetime_str, # 存储目标时间
                    "content": reminder_msg
                }

                # 添加到内存列表并保存到文件
                with recurring_reminder_lock:
                    recurring_reminders.append(new_reminder)
                    save_recurring_reminders() # 保存更新后的列表

                logger.info(f"【长期一次性】提醒已添加并保存到文件。用户: {user_id}, 时间: {target_datetime_str}, 内容: '{reminder_msg}'")

                log_original_message_to_memory(user_id, message_content)

                # 发送确认消息
                confirmation_prompt = f"""用户刚才的请求是："{message_content}"。
根据这个请求，你已经成功为他设置了一个【一次性】提醒。
这个提醒将在【指定时间】 {target_datetime_str} 触发。
提醒的核心内容是：'{reminder_msg}'。
请你用自然、友好的语气回复用户，告诉他这个【一次性】提醒已经设置好了，确认好具体的日期时间和提醒内容。"""
                # 使用格式化后的时间发送给用户
                friendly_time = target_dt.strftime('%Y年%m月%d日 %H:%M')
                send_confirmation_reply(user_id, confirmation_prompt, f"[长期一次性提醒已设置: {reminder_msg}]", f"好嘞！【一次性提醒】设置好啦，我会在 {friendly_time} 提醒你：{reminder_msg}")
                return True

            # --- 6c. 重复性每日提醒 ---
            elif reminder_type == "recurring":
                try:
                    time_str = reminder_data['time_str']
                    datetime.strptime(time_str, '%H:%M') # 验证 HH:MM 格式
                except (KeyError, ValueError, TypeError) as val_e:
                    logger.error(f"解析AI返回的 'recurring' 提醒数据失败。用户: {user_id}, 数据: {reminder_data}, 错误: {val_e}")
                    error_prompt = f"用户想设置每日提醒（原始请求 '{message_content}'），但我没理解好时间 ({type(val_e).__name__})。请用你的语气抱歉地告诉用户没听懂，并请他们用明确的'每天几点几分'格式再说，比如'每天早上8点'或'每天22:30'。"
                    fallback = "抱歉呀，我好像没太明白你说的每日提醒时间，设置失败了。能麻烦你说清楚是'每天几点几分'吗？比如 '每天早上8点' 或者 '每天22:30' 这样。"
                    send_error_reply(user_id, error_prompt, fallback, f"Recurring数据解析失败 ({type(val_e).__name__})")
                    return False

                logger.info(f"准备为用户 {user_id} 添加【每日重复】提醒，时间: {time_str}，内容: '{reminder_msg}'")

                # 创建要存储的提醒信息字典 (包含类型)
                new_reminder = {
                    "reminder_type": "recurring", # 明确类型
                    "user_id": user_id,
                    "time_str": time_str, # 存储 HH:MM
                    "content": reminder_msg
                }

                # 添加到内存列表并保存到文件
                with recurring_reminder_lock:
                    # 检查是否已存在完全相同的重复提醒
                    exists = any(
                        r.get('reminder_type') == 'recurring' and
                        r.get('user_id') == user_id and
                        r.get('time_str') == time_str and
                        r.get('content') == reminder_msg
                        for r in recurring_reminders
                    )
                    if not exists:
                        recurring_reminders.append(new_reminder)
                        save_recurring_reminders()
                        logger.info(f"【每日重复】提醒已添加并保存。用户: {user_id}, 时间: {time_str}, 内容: '{reminder_msg}'")
                    else:
                        logger.info(f"相同的【每日重复】提醒已存在，未重复添加。用户: {user_id}, 时间: {time_str}")
                        # 可以选择告知用户提醒已存在
                        # send_reply(user_id, user_id, user_id, "[重复提醒已存在]", f"嗯嗯，这个 '{reminder_msg}' 的每日 {time_str} 提醒我已经记下啦，不用重复设置哦。")
                        # return True # 即使未添加，也认为设置意图已满足

                log_original_message_to_memory(user_id, message_content)

                # 向用户发送确认消息
                confirmation_prompt = f"""用户刚才的请求是："{message_content}"。
根据这个请求，你已经成功为他设置了一个【每日重复】提醒。
这个提醒将在【每天】的 {time_str} 触发。
提醒的核心内容是：'{reminder_msg}'。
请你用自然、友好的语气回复用户，告诉他【每日】提醒已经设置好了，确认时间和提醒内容。强调这是每天都会提醒的。"""
                send_confirmation_reply(user_id, confirmation_prompt, f"[每日提醒已设置: {reminder_msg}]", f"好嘞！【每日提醒】设置好啦，以后我【每天】 {time_str} 都会提醒你：{reminder_msg}")
                return True

            # --- 6d. 未知类型 ---
            else:
                 logger.error(f"AI 返回了未知的提醒类型: '{reminder_type}'。用户: {user_id}, 数据: {reminder_data}")
                 error_prompt = f"用户想设置提醒（原始请求 '{message_content}'），但我有点糊涂了，没搞清楚时间或者类型。请用你的语气抱歉地告诉用户，请他们说得更清楚一点，比如是几分钟后、明天几点、还是每天提醒。"
                 fallback = "哎呀，我有点没搞懂你的提醒要求，是几分钟后提醒，还是指定某个时间点，或者是每天都提醒呀？麻烦说清楚点我才能帮你设置哦。"
                 send_error_reply(user_id, error_prompt, fallback, f"未知提醒类型 '{reminder_type}'")
                 return False

        except (json.JSONDecodeError, KeyError, ValueError, TypeError) as json_e:
            # 处理 JSON 解析本身或后续访问键值对的错误
            response_cleaned_str = response_cleaned if 'response_cleaned' in locals() else 'N/A'
            logger.error(f"解析AI返回的提醒JSON失败 (分类器 v2)。用户: {user_id}, 原始响应: '{response}', 清理后: '{response_cleaned_str}', 错误: {json_e}")
            error_prompt = f"用户想设置提醒（原始请求可能是 '{message_content}'），但我好像没完全理解时间或者内容，解析的时候出错了 ({type(json_e).__name__})。请用你的语气抱歉地告诉用户没听懂，并请他们换种方式说，比如'30分钟后提醒我...'或'每天下午3点叫我...'。"
            fallback = "抱歉呀，我好像没太明白你的意思，设置提醒失败了。能麻烦你换种方式再说一遍吗？比如 '30分钟后提醒我...' 或者 '每天下午3点叫我...' 这种。"
            send_error_reply(user_id, error_prompt, fallback, f"JSON解析失败 ({type(json_e).__name__})")
            return False

    except Exception as e:
        # 捕获此函数中其他所有未预料的错误
        logger.error(f"处理用户 {user_id} 的提醒请求 '{message_content}' 时发生未预料的错误 (分类器 v2): {str(e)}", exc_info=True)
        error_prompt = f"在处理用户设置提醒的请求（可能是 '{message_content}'）时，发生了一个我没预料到的内部错误（{type(e).__name__}）。请用你的语气向用户表达歉意，说明暂时无法完成设置，并建议他们稍后再试。"
        fallback = "哎呀，好像内部出了点小问题，暂时没法帮你设置提醒了，非常抱歉！要不稍等一下再试试看？"
        send_error_reply(user_id, error_prompt, fallback, f"通用处理错误 ({type(e).__name__})")
        return False

def extract_last_json_or_null(ai_response_text: str) -> Optional[str]:
    """
    从AI的原始响应文本中清理并提取最后一个有效的JSON对象字符串或字面量 "null"。

    Args:
        ai_response_text: AI返回的原始文本。

    Returns:
        如果找到有效的JSON对象，则返回其字符串形式。
        如果AI明确返回 "null" (清理后)，则返回字符串 "null"。
        如果没有找到有效的JSON或 "null"，则返回 None。
    """
    if ai_response_text is None:
        return None

    # 步骤 1: 移除常见的Markdown代码块标记，并去除首尾空格
    # 这个正则表达式会移除 ```json\n, ```json, \n```, ```
    processed_text = re.sub(r"```json\n?|\n?```", "", ai_response_text).strip()

    # 步骤 2: 检查清理后的文本是否完全是 "null" (不区分大小写)
    # 这是AI指示非提醒请求的明确信号
    if processed_text.lower() == 'null':
        return "null" # 返回字面量字符串 "null"

    # 步骤 3: 查找所有看起来像JSON对象的子字符串
    # re.DOTALL 使得 '.' 可以匹配换行符
    # 这个正则表达式会找到所有以 '{' 开头并以 '}' 结尾的非重叠子串
    json_candidates = re.findall(r'\{.*?\}', processed_text, re.DOTALL)

    if not json_candidates:
        # 没有找到任何类似JSON的结构，并且它也不是 "null"
        return None

    # 步骤 4: 从后往前尝试解析每个候选JSON字符串
    for candidate_str in reversed(json_candidates):
        try:
            # 尝试解析以验证它是否是有效的JSON
            json.loads(candidate_str)
            # 如果成功解析，说明这是最后一个有效的JSON对象字符串
            return candidate_str
        except json.JSONDecodeError:
            # 解析失败，继续尝试前一个候选者
            continue

    # 如果所有候选者都解析失败
    return None

def format_delay_approx(delay_seconds, target_dt):
    """将延迟秒数格式化为用户友好的大致时间描述。"""
    if delay_seconds < 60:
        # 少于1分钟，显示秒
        return f"大约 {int(delay_seconds)} 秒后"
    elif delay_seconds < 3600:
        # 少于1小时，显示分钟
        return f"大约 {int(delay_seconds / 60)} 分钟后"
    elif delay_seconds < 86400:
        # 少于1天，显示小时和分钟
        hours = int(delay_seconds / 3600)
        minutes = int((delay_seconds % 3600) / 60)
        # 如果分钟数为0，则只显示小时
        return f"大约 {hours} 小时" + (f" {minutes} 分钟后" if minutes > 0 else "后")
    else:
        # 超过1天，显示天数和目标日期时间
        days = int(delay_seconds / 86400)
        # 使用中文日期时间格式
        return f"大约 {days} 天后 ({target_dt.strftime('%Y年%m月%d日 %H:%M')}左右)"

def log_original_message_to_memory(user_id, message_content):
    """将设置提醒的原始用户消息记录到记忆日志文件（如果启用了记忆功能）。"""
    if ENABLE_MEMORY: # 检查是否启用了记忆功能
        try:
            # 获取用户对应的 prompt 文件名（或用户昵称）
            prompt_name = prompt_mapping.get(user_id, user_id)
            safe_user_id = sanitize_user_id_for_filename(user_id)
            safe_prompt_name = sanitize_user_id_for_filename(prompt_name)
            # 构建日志文件路径
            log_file = os.path.join(root_dir, MEMORY_TEMP_DIR, f'{safe_user_id}_{safe_prompt_name}_log.txt')
            # 准备日志条目，记录原始用户消息
            log_entry = f"{datetime.now().strftime('%Y-%m-%d %A %H:%M:%S')} | [{user_id}] {message_content}\n"
            # 确保目录存在
            os.makedirs(os.path.dirname(log_file), exist_ok=True)

            # 增强编码处理的写入
            try:
                with open(log_file, 'a', encoding='utf-8') as f:
                    f.write(log_entry)
            except UnicodeEncodeError as e:
                logger.warning(f"UTF-8编码失败，尝试清理特殊字符: {log_file}, 错误: {e}")
                # 清理无法编码的字符
                clean_content = message_content.encode('utf-8', errors='ignore').decode('utf-8')
                clean_log_entry = f"{datetime.now().strftime('%Y-%m-%d %A %H:%M:%S')} | [{user_id}] {clean_content}\n"
                with open(log_file, 'a', encoding='utf-8') as f:
                    f.write(clean_log_entry)
                logger.info(f"已清理特殊字符并写入提醒记忆日志: {log_file}")
        except Exception as write_err:
            logger.error(f"写入用户 {user_id} 的提醒设置记忆日志失败: {write_err}")

def send_confirmation_reply(user_id, confirmation_prompt, log_context, fallback_message):
    """使用 AI 生成并发送提醒设置成功的确认消息，包含备用消息逻辑。"""
    logger.debug(f"准备发送给 AI 用于生成确认消息的提示词（部分）: {confirmation_prompt[:250]}...")
    try:
        # 调用 AI 生成确认回复，存储上下文
        confirmation_msg = get_deepseek_response(confirmation_prompt, user_id=user_id, store_context=True)
        logger.info(f"已为用户 {user_id} 生成提醒确认消息: {confirmation_msg[:100]}...")
        # 使用 send_reply 发送 AI 生成的确认消息
        send_reply(user_id, user_id, user_id, log_context, confirmation_msg)
        logger.info(f"已通过 send_reply 向用户 {user_id} 发送提醒确认消息。")
    except Exception as api_err:
        # 如果 AI 调用失败
        logger.error(f"调用API为用户 {user_id} 生成提醒确认消息失败: {api_err}. 将使用备用消息。")
        try:
             # 尝试使用 send_reply 发送预设的备用确认消息
             send_reply(user_id, user_id, user_id, f"{log_context} [备用确认]", fallback_message, is_system_message=True)
        except Exception as send_fallback_err:
             # 如果连发送备用消息都失败了，记录严重错误
             logger.critical(f"发送备用确认消息也失败 ({log_context}): {send_fallback_err}")
    
def trigger_reminder(user_id, timer_id, reminder_message):
    """当短期提醒到期时由 threading.Timer 调用的函数。"""
    global is_sending_message

    timer_key = (user_id, timer_id)
    logger.info(f"触发【短期】提醒 (ID: {timer_id})，用户 {user_id}，内容: {reminder_message}")

    # 从活动计时器列表中移除 (短期提醒)
    with timer_lock:
        if timer_key in active_timers:
            del active_timers[timer_key]
        else:
             logger.warning(f"触发时未在 active_timers 中找到短期计时器键 {timer_key}。")

    if is_quiet_time() and not ALLOW_REMINDERS_IN_QUIET_TIME:
        logger.info(f"当前为安静时间：抑制【短期】提醒 (ID: {timer_id})，用户 {user_id}。")
        return

    try:
        # 创建提醒前缀，让AI知道这是一个提醒触发
        reminder_prefix = f"提醒触发：{reminder_message}"
        
        # 将提醒消息添加到用户的消息队列，而不是直接调用API
        current_time_str = datetime.now().strftime("%Y-%m-%d %A %H:%M:%S")
        formatted_message = f"[{current_time_str}] {reminder_prefix}"
        
        with queue_lock:
            if user_id not in user_queues:
                user_queues[user_id] = {
                    'messages': [formatted_message],
                    'sender_name': user_id,
                    'username': user_id,
                    'last_message_time': time.time()
                }
            else:
                user_queues[user_id]['messages'].append(formatted_message)
                user_queues[user_id]['last_message_time'] = time.time()
        
        logger.info(f"已将提醒消息 '{reminder_message}' 添加到用户 {user_id} 的消息队列，用以执行联网检查流程")

        # 可选：如果仍需语音通话功能，保留这部分
        if get_dynamic_config('USE_VOICE_CALL_FOR_REMINDERS', USE_VOICE_CALL_FOR_REMINDERS):
            try:
                wx.VoiceCall(user_id)
                logger.info(f"通过语音通话提醒用户 {user_id} (短期提醒)。")
            except Exception as voice_err:
                logger.error(f"语音通话提醒失败 (短期提醒)，用户 {user_id}: {voice_err}")

    except Exception as e:
        logger.error(f"处理【短期】提醒失败 (ID: {timer_id})，用户 {user_id}: {str(e)}", exc_info=True)
        # 即使出错，也不再使用原来的直接发送备用消息方法
        # 而是尽可能添加到队列
        try:
            fallback_msg = f"[{datetime.now().strftime('%Y-%m-%d %A %H:%M:%S')}] 提醒时间到：{reminder_message}"
            with queue_lock:
                if user_id in user_queues:
                    user_queues[user_id]['messages'].append(fallback_msg)
                    user_queues[user_id]['last_message_time'] = time.time()
                else:
                    user_queues[user_id] = {
                        'messages': [fallback_msg],
                        'sender_name': user_id,
                        'username': user_id,
                        'last_message_time': time.time()
                    }
            logger.info(f"已将备用提醒消息添加到用户 {user_id} 的消息队列")
        except Exception as fallback_e:
            logger.error(f"添加提醒备用消息到队列失败，用户 {user_id}: {fallback_e}")


def log_ai_reply_to_memory(username, reply_part):
    """将 AI 的回复部分记录到用户的记忆日志文件中。"""
    if not ENABLE_MEMORY:  # 双重检查是否意外调用
         return
    try:
        prompt_name = prompt_mapping.get(username, username)  # 使用配置的提示名作为 AI 身份
        log_file = os.path.join(root_dir, MEMORY_TEMP_DIR, f'{username}_{prompt_name}_log.txt')
        log_entry = f"{datetime.now().strftime('%Y-%m-%d %A %H:%M:%S')} | [{prompt_name}] {reply_part}\n"

        # 确保日志目录存在
        os.makedirs(os.path.dirname(log_file), exist_ok=True)

        # 增强编码处理的写入
        try:
            with open(log_file, 'a', encoding='utf-8') as f:
                f.write(log_entry)
        except UnicodeEncodeError as e:
            logger.warning(f"UTF-8编码失败，尝试清理特殊字符: {log_file}, 错误: {e}")
            # 清理无法编码的字符
            clean_reply = reply_part.encode('utf-8', errors='ignore').decode('utf-8')
            clean_log_entry = f"{datetime.now().strftime('%Y-%m-%d %A %H:%M:%S')} | [{prompt_name}] {clean_reply}\n"
            with open(log_file, 'a', encoding='utf-8') as f:
                f.write(clean_log_entry)
            logger.info(f"已清理特殊字符并写入AI回复记忆日志: {log_file}")
    except Exception as log_err:
        logger.error(f"记录 AI 回复到记忆日志失败，用户 {username}: {log_err}")

def load_recurring_reminders():
    """从 JSON 文件加载重复和长期一次性提醒到内存中。"""
    global recurring_reminders
    reminders_loaded = []
    try:
        if os.path.exists(RECURRING_REMINDERS_FILE):
            with open(RECURRING_REMINDERS_FILE, 'r', encoding='utf-8') as f:
                loaded_data = json.load(f)
                if isinstance(loaded_data, list):
                    valid_reminders_count = 0
                    now = datetime.now() # 获取当前时间用于检查一次性提醒是否已过期
                    for item in loaded_data:
                        # 基本结构验证
                        if not (isinstance(item, dict) and
                                'reminder_type' in item and
                                'user_id' in item and
                                'content' in item):
                            logger.warning(f"跳过无效格式的提醒项: {item}")
                            continue

                        user_id = item.get('user_id')
                        reminder_type = item.get('reminder_type')
                        content = item.get('content')

                        # 用户有效性检查
                        if user_id not in user_names:
                             logger.warning(f"跳过未在监听列表中的用户提醒: {user_id}")
                             continue

                        # 类型特定验证
                        is_valid = False
                        if reminder_type == 'recurring':
                            time_str = item.get('time_str')
                            if time_str:
                                try:
                                    datetime.strptime(time_str, '%H:%M')
                                    is_valid = True
                                except ValueError:
                                    logger.warning(f"跳过无效时间格式的重复提醒: {item}")
                            else:
                                logger.warning(f"跳过缺少 time_str 的重复提醒: {item}")
                        elif reminder_type == 'one-off':
                            target_datetime_str = item.get('target_datetime_str')
                            if target_datetime_str:
                                try:
                                    target_dt = datetime.strptime(target_datetime_str, '%Y-%m-%d %H:%M')
                                    # 只加载未过期的一次性提醒
                                    if target_dt > now:
                                        is_valid = True
                                    else:
                                        logger.info(f"跳过已过期的一次性提醒: {item}")
                                except ValueError:
                                    logger.warning(f"跳过无效日期时间格式的一次性提醒: {item}")
                            else:
                                logger.warning(f"跳过缺少 target_datetime_str 的一次性提醒: {item}")
                        else:
                            logger.warning(f"跳过未知 reminder_type 的提醒: {item}")

                        if is_valid:
                            reminders_loaded.append(item)
                            valid_reminders_count += 1

                    # 使用锁安全地更新全局列表
                    with recurring_reminder_lock:
                        recurring_reminders = reminders_loaded
                    logger.info(f"成功从 {RECURRING_REMINDERS_FILE} 加载 {valid_reminders_count} 条有效提醒。")
                else:
                    logger.error(f"{RECURRING_REMINDERS_FILE} 文件内容不是有效的列表格式。将初始化为空列表。")
                    with recurring_reminder_lock:
                        recurring_reminders = []
        else:
            logger.info(f"{RECURRING_REMINDERS_FILE} 文件未找到。将以无提醒状态启动。")
            with recurring_reminder_lock:
                recurring_reminders = []
    except json.JSONDecodeError:
        logger.error(f"解析 {RECURRING_REMINDERS_FILE} 文件 JSON 失败。将初始化为空列表。")
        with recurring_reminder_lock:
            recurring_reminders = []
    except Exception as e:
        logger.error(f"加载提醒失败: {str(e)}", exc_info=True)
        with recurring_reminder_lock:
            recurring_reminders = [] # 确保出错时列表也被初始化

def save_recurring_reminders():
    """将内存中的当前提醒列表（重复和长期一次性）保存到 JSON 文件。"""
    global recurring_reminders
    with recurring_reminder_lock: # 获取锁保证线程安全
        temp_file_path = RECURRING_REMINDERS_FILE + ".tmp"
        # 创建要保存的列表副本，以防在写入时列表被其他线程修改
        reminders_to_save = list(recurring_reminders)
        try:
            with open(temp_file_path, 'w', encoding='utf-8') as f:
                json.dump(reminders_to_save, f, ensure_ascii=False, indent=4)
            shutil.move(temp_file_path, RECURRING_REMINDERS_FILE)
            logger.info(f"成功将 {len(reminders_to_save)} 条提醒保存到 {RECURRING_REMINDERS_FILE}")
        except Exception as e:
            logger.error(f"保存提醒失败: {str(e)}", exc_info=True)
            if os.path.exists(temp_file_path):
                try:
                    os.remove(temp_file_path)
                except OSError:
                    pass

def recurring_reminder_checker():
    """后台线程函数，每分钟检查是否有到期的重复或长期一次性提醒。"""
    last_checked_minute_str = None # 记录上次检查的 YYYY-MM-DD HH:MM
    while True:
        try:
            now = datetime.now()
            # 需要精确到分钟进行匹配
            current_datetime_minute_str = now.strftime("%Y-%m-%d %H:%M")
            current_time_minute_str = now.strftime("%H:%M") # 仅用于匹配每日重复

            # 仅当分钟数变化时才执行检查
            if current_datetime_minute_str != last_checked_minute_str:
                reminders_to_trigger_now = []
                reminders_to_remove_indices = [] # 记录需要删除的一次性提醒的索引

                # 在锁保护下读取当前的提醒列表副本
                with recurring_reminder_lock:
                    current_reminders_copy = list(recurring_reminders) # 创建副本

                for index, reminder in enumerate(current_reminders_copy):
                    reminder_type = reminder.get('reminder_type')
                    user_id = reminder.get('user_id')
                    content = reminder.get('content')
                    should_trigger = False

                    if reminder_type == 'recurring':
                        # 检查每日重复提醒 (HH:MM)
                        if reminder.get('time_str') == current_time_minute_str:
                            should_trigger = True
                            logger.info(f"匹配到每日重复提醒: 用户 {user_id}, 时间 {current_time_minute_str}, 内容: {content}")
                    elif reminder_type == 'one-off':
                        # 检查长期一次性提醒 (YYYY-MM-DD HH:MM)
                        if reminder.get('target_datetime_str') == current_datetime_minute_str:
                            should_trigger = True
                            # 标记此一次性提醒以便稍后删除
                            reminders_to_remove_indices.append(index)
                            logger.info(f"匹配到长期一次性提醒: 用户 {user_id}, 时间 {current_datetime_minute_str}, 内容: {content}")

                    if should_trigger:
                        reminders_to_trigger_now.append(reminder.copy()) # 添加副本到触发列表

                # --- 触发提醒 ---
                if reminders_to_trigger_now:
                    logger.info(f"当前时间 {current_datetime_minute_str}，发现 {len(reminders_to_trigger_now)} 条到期的提醒。")
                    if is_quiet_time() and not ALLOW_REMINDERS_IN_QUIET_TIME:
                        logger.info(f"处于安静时间，将抑制 {len(reminders_to_trigger_now)} 条提醒。")
                    else:
                        for reminder in reminders_to_trigger_now:
                            user_id = reminder['user_id']
                            content = reminder['content']
                            reminder_type = reminder['reminder_type'] # 获取类型用于日志和提示
                            logger.info(f"正在为用户 {user_id} 触发【{reminder_type}】提醒：{content}")

                            # 修改：不再直接调用API，而是将提醒添加到消息队列
                            try:
                                # 构造提醒消息前缀
                                if reminder_type == 'recurring':
                                    prefix = f"每日提醒：{content}"
                                else: # one-off
                                    prefix = f"一次性提醒：{content}"

                                # 将提醒添加到用户的消息队列
                                formatted_message = f"[{now.strftime('%Y-%m-%d %A %H:%M:%S')}] {prefix}"
                                
                                with queue_lock:
                                    if user_id not in user_queues:
                                        user_queues[user_id] = {
                                            'messages': [formatted_message],
                                            'sender_name': user_id,
                                            'username': user_id,
                                            'last_message_time': time.time()
                                        }
                                    else:
                                        user_queues[user_id]['messages'].append(formatted_message)
                                        user_queues[user_id]['last_message_time'] = time.time()
                                
                                logger.info(f"已将{reminder_type}提醒 '{content}' 添加到用户 {user_id} 的消息队列，用以执行联网检查流程")

                                # 保留语音通话功能（如果启用）
                                if get_dynamic_config('USE_VOICE_CALL_FOR_REMINDERS', USE_VOICE_CALL_FOR_REMINDERS):
                                    try:
                                        wx.VoiceCall(user_id)
                                        logger.info(f"通过语音通话提醒用户 {user_id} ({reminder_type}提醒)。")
                                    except Exception as voice_err:
                                        logger.error(f"语音通话提醒失败 ({reminder_type}提醒)，用户 {user_id}: {voice_err}")

                            except Exception as trigger_err:
                                logger.error(f"将提醒添加到消息队列失败，用户 {user_id}，提醒：{content}：{trigger_err}")

                # --- 删除已触发的一次性提醒 ---
                if reminders_to_remove_indices:
                    logger.info(f"准备从列表中删除 {len(reminders_to_remove_indices)} 条已触发的一次性提醒。")
                    something_removed = False
                    with recurring_reminder_lock:
                        # 从后往前删除，避免索引错乱
                        indices_to_delete_sorted = sorted(reminders_to_remove_indices, reverse=True)
                        original_length = len(recurring_reminders)
                        for index in indices_to_delete_sorted:
                            # 再次检查索引是否有效（理论上应该总是有效）
                            if 0 <= index < len(recurring_reminders):
                                removed_item = recurring_reminders.pop(index)
                                logger.debug(f"已从内存列表中删除索引 {index} 的一次性提醒: {removed_item.get('content')}")
                                something_removed = True
                            else:
                                logger.warning(f"尝试删除索引 {index} 时发现其无效（当前列表长度 {len(recurring_reminders)}）。")

                        if something_removed:
                            # 只有实际删除了内容才保存文件
                            logger.info(f"已从内存中删除 {original_length - len(recurring_reminders)} 条一次性提醒，正在保存更新后的列表...")
                            save_recurring_reminders() # 保存更新后的列表
                        else:
                            logger.info("没有实际删除任何一次性提醒（可能索引无效或列表已空）。")

                # 更新上次检查的分钟数
                last_checked_minute_str = current_datetime_minute_str

            # 休眠，接近一分钟检查一次
            time.sleep(58)

        except Exception as e:
            logger.error(f"提醒检查器循环出错: {str(e)}", exc_info=True)
            time.sleep(60) # 出错后等待时间稍长

# --- 检测是否需要联网搜索的函数 ---
def should_skip_online_detection_fast(message: str) -> bool:
    """
    对明显不需要联网的短消息做本地快速判断，避免每条私聊都先调用一次模型。
    返回 True 表示可以跳过 AI 联网检测。
    """
    text = str(message or "")
    stripped = re.sub(r"^\[[^\]]+\]\s*", "", text).strip()
    if not stripped:
        return True

    lowered = stripped.lower()
    if re.search(r"https?://|www\.", lowered):
        return False

    strong_online_keywords = [
        "天气", "新闻", "热搜", "股票", "股价", "基金", "汇率", "航班",
        "官网", "网页", "网站", "链接", "网址", "搜索", "查一下", "帮我查",
        "联网", "实时", "最新消息", "最新新闻", "最近新闻",
        "weather", "news", "stock", "exchange rate", "official site",
        "website", "search", "lookup", "latest news",
    ]
    if any(keyword in lowered for keyword in strong_online_keywords):
        return False

    return len(stripped) <= 120


def needs_online_search(message: str, user_id: str) -> Optional[str]:
    """
    使用主 AI 判断用户消息是否需要联网搜索，并返回需要搜索的内容。

    参数:
        message (str): 用户的消息。
        user_id (str): 用户标识符 (用于日志)。

    返回:
        Optional[str]: 如果需要联网搜索，返回需要搜索的内容；否则返回 None。
    """
    if not ENABLE_ONLINE_API:  # 如果全局禁用，直接返回 None
        return None

    if should_skip_online_detection_fast(message):
        logger.info(f"快速判断用户 {user_id} 的消息不需要联网。")
        return None

    # 构建用于检测的提示词
    detection_prompt = f"""
请判断以下用户消息是否明确需要查询当前、实时或非常具体的外部信息（例如：{SEARCH_DETECTION_PROMPT}）。
用户消息："{message}"

如果需要联网搜索，请回答 "需要联网"，并在下一行提供你认为需要搜索的内容。
如果不需要联网搜索（例如：常规聊天、询问一般知识、历史信息、角色扮演对话等），请只回答 "不需要联网"。
请不要添加任何其他解释。
"""
    try:
        # 根据配置选择使用辅助模型或主模型
        if ENABLE_ASSISTANT_MODEL:
            logger.info(f"向辅助模型发送联网检测请求，用户: {user_id}，消息: '{message[:50]}...'")
            response = get_assistant_response(detection_prompt, f"online_detection_{user_id}")
        else:
            logger.info(f"向主 AI 发送联网检测请求，用户: {user_id}，消息: '{message[:50]}...'")
            response = get_deepseek_response(detection_prompt, user_id=f"online_detection_{user_id}", store_context=False)

        # 清理并判断响应
        cleaned_response = response.strip()
        if "</think>" in cleaned_response:
            cleaned_response = cleaned_response.split("</think>", 1)[1].strip()
        
        if ENABLE_ASSISTANT_MODEL:
            logger.info(f"辅助模型联网检测响应: '{cleaned_response}'")
        else:
            logger.info(f"主模型联网检测响应: '{cleaned_response}'")

        if "不需要联网" in cleaned_response:
            logger.info(f"用户 {user_id} 的消息不需要联网。")
            return None
        elif "需要联网" in cleaned_response:
            # 提取需要搜索的内容
            search_content = cleaned_response.split("\n", 1)[1].strip() if "\n" in cleaned_response else ""
            logger.info(f"检测到用户 {user_id} 的消息需要联网，搜索内容: '{search_content}'")
            return search_content
        else:
            logger.warning(f"无法解析联网检测响应，用户: {user_id}，响应: '{cleaned_response}'")
            return None

    except Exception as e:
        logger.error(f"联网检测失败，用户: {user_id}，错误: {e}", exc_info=True)
        return None  # 出错时默认不需要联网

# --- 调用在线模型的函数 ---
def get_online_model_response(query: str, user_id: str) -> Optional[str]:
    """
    使用配置的在线 API 获取搜索结果。

    参数:
        query (str): 要发送给在线模型的查询（通常是用户消息）。
        user_id (str): 用户标识符 (用于日志)。

    返回:
        Optional[str]: 在线 API 的回复内容，如果失败则返回 None。
    """
    if not online_client: # 检查在线客户端是否已成功初始化
        logger.error(f"在线 API 客户端未初始化，无法为用户 {user_id} 执行在线搜索。")
        return None

    # 获取当前时间并格式化为字符串
    current_time_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    # 结合固定的提示词、当前时间和用户查询
    online_query_prompt = f"请在互联网上查找相关信息，忽略过时信息，并给出简要的回答。\n{ONLINE_FIXED_PROMPT}\n当前时间：{current_time_str}\n\n{query}"

    try:
        logger.info(f"调用在线 API - 用户: {user_id}, 查询: '{query[:100]}...'")
        # 使用 online_client 调用在线模型
        use_web_search_tool = bool(get_dynamic_config('ONLINE_USE_WEB_SEARCH_TOOL', globals().get('ONLINE_USE_WEB_SEARCH_TOOL', True)))
        base_url = str(get_dynamic_config('ONLINE_BASE_URL', globals().get('ONLINE_BASE_URL', ONLINE_BASE_URL)) or ONLINE_BASE_URL)
        if use_web_search_tool and _is_openai_api_base_url(base_url) and hasattr(online_client, "responses"):
            search_context_size = str(get_dynamic_config('ONLINE_SEARCH_CONTEXT_SIZE', globals().get('ONLINE_SEARCH_CONTEXT_SIZE', 'medium')) or 'medium').strip().lower()
            if search_context_size not in ('low', 'medium', 'high'):
                search_context_size = 'medium'
            response = online_client.responses.create(
                model=str(get_dynamic_config('ONLINE_MODEL', globals().get('ONLINE_MODEL', ONLINE_MODEL)) or ONLINE_MODEL),
                tools=[{"type": "web_search", "search_context_size": search_context_size}],
                tool_choice="auto",
                input=online_query_prompt,
            )
            reply = str(getattr(response, "output_text", "") or "").strip()
            if not reply:
                logger.warning(f"OpenAI web_search returned empty output text for user {user_id}")
                return None
            logger.info(f"OpenAI web_search response (user {user_id}): {reply[:500]}")
            return reply

        response = _chat_completions_create(
            online_client,
            model=ONLINE_MODEL,
            messages=[{"role": "user", "content": online_query_prompt}],
            temperature=ONLINE_API_TEMPERATURE,
            max_tokens=ONLINE_API_MAX_TOKEN,
            stream=False
        )
        if not response.choices:
            logger.error(f"在线 API 返回了空的选择项，用户: {user_id}")
            return None

        # 检查在线API是否返回了空的消息内容
        message_content = response.choices[0].message.content
        if message_content is None:
            logger.error(f"在线API返回了空的信息，可能是因为触发了安全检查机制，请修改Prompt并清空上下文再试 (用户: {user_id})")
            return None

        reply = message_content.strip()
        # 清理回复，去除思考过程
        if "</think>" in reply:
            reply = reply.split("</think>", 1)[1].strip()
        logger.info(f"在线 API 响应 (用户 {user_id}): {reply}")
        return reply

    except Exception as e:
        logger.error(f"调用在线 API 失败，用户: {user_id}: {e}", exc_info=True)
        return "抱歉，在线搜索功能暂时出错了。"

def monitor_memory_usage():
    import psutil
    MEMORY_THRESHOLD = 328  # 内存使用阈值328MB
    while True:
        process = psutil.Process(os.getpid())
        memory_usage = process.memory_info().rss / 1024 / 1024  # MB
        logger.info(f"当前内存使用: {memory_usage:.2f} MB")
        if memory_usage > MEMORY_THRESHOLD:
            logger.warning(f"内存使用超过阈值 ({MEMORY_THRESHOLD} MB)，执行垃圾回收")
            import gc
            gc.collect()
        time.sleep(600)

# 发送心跳的函数
heartbeat_session_lock = threading.Lock()
heartbeat_session = _create_local_http_session(pool_size=1)
heartbeat_consecutive_failures = 0
heartbeat_last_warning_time = 0

def _reset_heartbeat_session():
    global heartbeat_session
    with heartbeat_session_lock:
        try:
            heartbeat_session.close()
        except Exception:
            pass
        heartbeat_session = _create_local_http_session(pool_size=1)

def send_heartbeat():
    """向Flask后端发送心跳信号"""
    global heartbeat_consecutive_failures, heartbeat_last_warning_time
    heartbeat_url = f"{FLASK_SERVER_URL_BASE}/bot_heartbeat"
    payload = {
        'status': 'alive',
        'pid': os.getpid() # 发送当前进程PID，方便调试
    }
    try:
        with heartbeat_session_lock:
            response = heartbeat_session.post(heartbeat_url, json=payload, timeout=5)
        if response.status_code == 200:
            if heartbeat_consecutive_failures:
                logger.info(f"心跳连接恢复 (PID: {os.getpid()})")
            heartbeat_consecutive_failures = 0
            logger.debug(f"心跳发送成功至 {heartbeat_url} (PID: {os.getpid()})")
        else:
            logger.warning(f"发送心跳失败，状态码: {response.status_code} (PID: {os.getpid()})")
    except requests.exceptions.RequestException as e:
        heartbeat_consecutive_failures += 1
        now = time.time()
        if _is_local_socket_exhaustion_error(e):
            if heartbeat_consecutive_failures == 1 or now - heartbeat_last_warning_time >= 30:
                logger.warning(f"心跳连接暂时失败：本机端口复用/占用异常，已连续失败 {heartbeat_consecutive_failures} 次 (PID: {os.getpid()})")
                heartbeat_last_warning_time = now
        else:
            if heartbeat_consecutive_failures == 1 or now - heartbeat_last_warning_time >= 30:
                logger.error(f"发送心跳时发生网络错误: {e} (PID: {os.getpid()})")
                heartbeat_last_warning_time = now
        _reset_heartbeat_session()
    except Exception as e:
        logger.error(f"发送心跳时发生未知错误: {e} (PID: {os.getpid()})")


# 心跳线程函数
def heartbeat_thread_func():
    """心跳线程，定期发送心跳"""
    logger.info(f"机器人心跳线程启动 (PID: {os.getpid()})，每 {HEARTBEAT_INTERVAL} 秒发送一次心跳。")
    while True:
        send_heartbeat()
        time.sleep(HEARTBEAT_INTERVAL)

# 保存用户计时器状态的函数
def save_user_timers():
    """将用户计时器状态保存到文件"""
    temp_file_path = USER_TIMERS_FILE + ".tmp"
    try:
        timer_data = {
            'user_timers': dict(user_timers),
            'user_wait_times': dict(user_wait_times)
        }
        with open(temp_file_path, 'w', encoding='utf-8') as f:
            json.dump(timer_data, f, ensure_ascii=False, indent=4)
        shutil.move(temp_file_path, USER_TIMERS_FILE)
        logger.info(f"用户计时器状态已保存到 {USER_TIMERS_FILE}")
    except Exception as e:
        logger.error(f"保存用户计时器状态失败: {e}", exc_info=True)
        if os.path.exists(temp_file_path):
            try:
                os.remove(temp_file_path)
            except OSError:
                pass

# 加载用户计时器状态的函数
def load_user_timers():
    """从文件加载用户计时器状态"""
    global user_timers, user_wait_times
    try:
        if os.path.exists(USER_TIMERS_FILE):
            with open(USER_TIMERS_FILE, 'r', encoding='utf-8') as f:
                timer_data = json.load(f)
                if isinstance(timer_data, dict):
                    loaded_user_timers = timer_data.get('user_timers', {})
                    loaded_user_wait_times = timer_data.get('user_wait_times', {})
                    
                    # 验证并恢复有效的计时器状态
                    restored_count = 0
                    for user in user_names:
                        if (user in loaded_user_timers and user in loaded_user_wait_times and
                            isinstance(loaded_user_timers[user], (int, float)) and
                            isinstance(loaded_user_wait_times[user], (int, float))):
                            user_timers[user] = loaded_user_timers[user]
                            user_wait_times[user] = loaded_user_wait_times[user]
                            restored_count += 1
                            logger.debug(f"已恢复用户 {user} 的计时器状态")
                        else:
                            # 如果没有保存的状态或状态无效，则初始化
                            reset_user_timer(user)
                            logger.debug(f"为用户 {user} 重新初始化计时器状态")
                    
                    logger.info(f"成功从 {USER_TIMERS_FILE} 恢复 {restored_count} 个用户的计时器状态")
                else:
                    logger.warning(f"{USER_TIMERS_FILE} 文件格式不正确，将重新初始化所有计时器")
                    initialize_all_user_timers()
        else:
            logger.info(f"{USER_TIMERS_FILE} 未找到，将初始化所有用户计时器")
            initialize_all_user_timers()
    except json.JSONDecodeError:
        logger.error(f"解析 {USER_TIMERS_FILE} 失败，将重新初始化所有计时器")
        initialize_all_user_timers()
    except Exception as e:
        logger.error(f"加载用户计时器状态失败: {e}", exc_info=True)
        initialize_all_user_timers()

def initialize_all_user_timers():
    """初始化所有用户的计时器"""
    for user in user_names:
        reset_user_timer(user)
    logger.info("所有用户计时器已重新初始化")


def main():
    try:
        # --- 启动前检查 ---
        logger.info("\033[32m进行启动前检查...\033[0m")

        # 预检查所有用户prompt文件
        for user in user_names:
            prompt_file = prompt_mapping.get(user, user)
            prompt_path = os.path.join(root_dir, 'prompts', f'{prompt_file}.md')
            if not os.path.exists(prompt_path):
                raise FileNotFoundError(f"用户 {user} 的prompt文件 {prompt_file}.md 不存在")

        # 确保临时目录存在
        memory_temp_dir = os.path.join(root_dir, MEMORY_TEMP_DIR)
        os.makedirs(memory_temp_dir, exist_ok=True)
        
        # 确保核心记忆目录存在（当启用单独文件存储时使用）
        core_memory_dir = os.path.join(root_dir, CORE_MEMORY_DIR)
        os.makedirs(core_memory_dir, exist_ok=True)

        # 加载聊天上下文
        logger.info("正在加载聊天上下文...")
        load_chat_contexts() # 调用加载函数

        if ENABLE_REMINDERS:
             logger.info("提醒功能已启用。")
             # 加载已保存的提醒 (包括重复和长期一次性)
             load_recurring_reminders()
             if not isinstance(ALLOW_REMINDERS_IN_QUIET_TIME, bool):
                  logger.warning("配置项 ALLOW_REMINDERS_IN_QUIET_TIME 的值不是布尔类型 (True/False)，可能导致意外行为。")
        else:
            logger.info("提醒功能已禁用 (所有类型提醒将无法使用)。")

        # --- 初始化 ---
        logger.info("\033[32m初始化微信接口和清理临时文件...\033[0m")
        clean_up_temp_files()
        # global wx
        # try:
        #     wx = WeChat()
        #     wx.Show()
        # except:
        #     logger.error(f"\033[31m无法初始化微信接口，请确保您安装的是微信3.9版本，并且已经登录！\033[0m")
        #     exit(1)

        listener_failures = []
        listener_successes = 0
        for user_name in _get_runtime_listen_users():
            if user_name == ROBOT_WX_NAME:
                logger.error(f"\033[31m监听列表或管理员账号中包含自己登录的微信昵称，请删除后再试！\033[0m")
                exit(1)
            try:
                ListenChat = _wx_add_listener(user_name)
            except Exception as exc:
                listener_failures.append((user_name, str(exc)))
                logger.error(
                    "添加监听用户 %s 失败，已跳过该用户并继续启动: %s",
                    user_name,
                    exc,
                    exc_info=True,
                )
                continue
            if ListenChat:
                listener_successes += 1
                logger.info(f"成功添加监听用户{ListenChat}")
            else:
                listener_failures.append((user_name, "AddListenChat returned no chat"))
                logger.error(f"\033[31m添加监听用户{user_name}失败，请确保您在用户列表填写的微信昵称/备注与实际完全匹配，并且不要包含表情符号和特殊符号，注意填写的不是自己登录的微信昵称!\033[0m")
        logger.info(
            "监听用户添加完成: 成功 %s，失败 %s",
            listener_successes,
            len(listener_failures),
        )
        
        # 初始化所有用户的自动消息计时器 - 总是初始化，以便功能开启时立即可用
        logger.info("正在加载用户自动消息计时器状态...")
        load_user_timers()  # 替换原来的初始化代码
        logger.info("用户自动消息计时器状态加载完成。")
        
        # 初始化群聊类型缓存
        if IGNORE_GROUP_CHAT_FOR_AUTO_MESSAGE:
            logger.info("主动消息群聊忽略功能已启用，正在初始化群聊类型缓存...")
            update_group_chat_cache()
            logger.info("群聊类型缓存初始化完成。")
        else:
            logger.info("主动消息群聊忽略功能已禁用。")

        # --- 启动窗口保活线程 ---
        logger.info("\033[32m启动窗口保活线程...\033[0m")
        listener_thread = threading.Thread(target=keep_alive, name="keep_alive")
        listener_thread.daemon = True
        listener_thread.start()
        logger.info("消息窗口保活已启动。")

        checker_thread = threading.Thread(target=check_inactive_users, name="InactiveUserChecker")
        checker_thread.daemon = True
        checker_thread.start()
        logger.info("非活跃用户检查与消息处理线程已启动。")
        if ENABLE_MEMORY:
            memory_thread = threading.Thread(target=memory_manager, name="MemoryManager")
            memory_thread.daemon = True
            memory_thread.start()
            logger.info("记忆管理线程已启动。")
        else:
             logger.info("记忆功能已禁用。")

        # 检查重复和长期一次性提醒
        if ENABLE_REMINDERS:
            reminder_checker_thread = threading.Thread(target=recurring_reminder_checker, name="ReminderChecker")
            reminder_checker_thread.daemon = True
            reminder_checker_thread.start()
            logger.info("提醒检查线程（重复和长期一次性）已启动。")

        # 自动消息 - 线程总是启动，但根据动态配置决定是否工作
        auto_message_thread = threading.Thread(target=check_user_timeouts, name="AutoMessageChecker")
        auto_message_thread.daemon = True
        auto_message_thread.start()
        current_auto_msg_status = get_dynamic_config('ENABLE_AUTO_MESSAGE', ENABLE_AUTO_MESSAGE)
        logger.info(f"主动消息检查线程已启动 (当前状态: {'启用' if current_auto_msg_status else '禁用'})。")

        jm_recommend_thread = threading.Thread(target=jm_daily_recommendation_checker, name="JmRecommendationChecker")
        jm_recommend_thread.daemon = True
        jm_recommend_thread.start()
        current_jm_recommend_status = get_dynamic_config('ENABLE_JM_RECOMMENDATION', globals().get('ENABLE_JM_RECOMMENDATION', False))
        logger.info(f"JM每日推荐线程已启动 (当前状态: {'启用' if current_jm_recommend_status else '禁用'})。")

        notification_thread = threading.Thread(
            target=local_notification_worker,
            name="LocalNotificationWorker",
            daemon=True,
        )
        notification_thread.start()
        logger.info(
            "本地通知队列线程已启动 (当前状态: %s)。",
            "启用" if _notification_gateway_enabled() else "禁用",
        )
        
        # 启动心跳线程
        heartbeat_th = threading.Thread(target=heartbeat_thread_func, name="BotHeartbeatThread", daemon=True)
        heartbeat_th.start()

        logger.info("\033[32mBOT已成功启动并运行中...\033[0m")

        # 启动内存使用监控线程
        monitor_memory_usage_thread = threading.Thread(target=monitor_memory_usage, name="MemoryUsageMonitor")
        monitor_memory_usage_thread.daemon = True
        monitor_memory_usage_thread.start()
        logger.info("内存使用监控线程已启动。")

                # 防止系统休眠
        try:
            ES_CONTINUOUS = 0x80000000
            ES_SYSTEM_REQUIRED = 0x00000001
            ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
            logger.info("已设置防止系统休眠。")
        except Exception as e:
            logger.warning(f"设置防止系统休眠失败: {e}")

        wx.KeepRunning()

        while True:
            time.sleep(60)

    except FileNotFoundError as e:
        logger.critical(f"初始化失败: 缺少必要的文件或目录 - {str(e)}")
        logger.error(f"\033[31m错误：{str(e)}\033[0m")
    except Exception as e:
        logger.critical(f"主程序发生严重错误: {str(e)}", exc_info=True)
    finally:
        logger.info("程序准备退出，执行清理操作...")
        notification_worker_stop_event.set()

        # 保存用户计时器状态（如果启用了自动消息）
        if get_dynamic_config('ENABLE_AUTO_MESSAGE', ENABLE_AUTO_MESSAGE):
            logger.info("程序退出前：保存用户计时器状态...")
            save_user_timers()

        # 取消活动的短期一次性提醒定时器
        with timer_lock:
            if active_timers:
                 logger.info(f"正在取消 {len(active_timers)} 个活动的短期一次性提醒定时器...")
                 cancelled_count = 0
                 # 使用 list(active_timers.items()) 创建副本进行迭代
                 for timer_key, timer in list(active_timers.items()):
                     try:
                         timer.cancel()
                         cancelled_count += 1
                     except Exception as cancel_err:
                         logger.warning(f"取消短期定时器 {timer_key} 时出错: {cancel_err}")
                 active_timers.clear()
                 logger.info(f"已取消 {cancelled_count} 个短期一次性定时器。")
            else:
                 logger.info("没有活动的短期一次性提醒定时器需要取消。")

        if 'async_http_handler' in globals() and isinstance(async_http_handler, AsyncHTTPHandler):
            logger.info("正在关闭异步HTTP日志处理器...")
            try:
                 async_http_handler.close()
                 logger.info("异步HTTP日志处理器已关闭。")
            except Exception as log_close_err:
                 logger.error(f"关闭异步日志处理器时出错: {log_close_err}")

        if 'heartbeat_session' in globals():
            try:
                heartbeat_session.close()
            except Exception:
                pass

        # 恢复系统休眠设置
        try:
            ES_CONTINUOUS = 0x80000000
            ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS)
            logger.info("已恢复系统休眠设置。")
        except Exception as e:
            logger.warning(f"恢复系统休眠设置失败: {e}")

        logger.info("执行最终临时文件清理...")
        clean_up_temp_files()
        logger.info("程序退出。")

if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        logger.info("接收到用户中断信号 (Ctrl+C)，程序将退出。")
    except Exception as e:
        logger.error(f"程序启动或运行期间发生未捕获的顶层异常: {str(e)}", exc_info=True)
        print(f"FALLBACK LOG: {datetime.now()} - CRITICAL ERROR - {str(e)}")
