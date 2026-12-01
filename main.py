"""输出改写器（Output Rewriter）for KiraAI.

本插件只做两件事，但都发生在**模型响应写入历史之前**：

1. 词面替换：把bot输出里的词换成另一个词（例如 星月 → 星师傅）。
   因为改的是 ``resp.text_response``，所以发送内容、会话记忆、出站归档
   三处完全一致 —— 模型下一轮读到的历史也是替换后的。

2. 无意义回复过滤（默认关闭）：整条回复只有「罐头话术」时不发送。
   过滤后往历史里写什么由 ``filter_placeholder`` 决定：
     * 自定义标签（默认 ``<retry/>``）：不发送，也不会被 z/S 聊天插件判成
       「AI 空消息」，因此一般不会被判成沉默轮；
     * ``<msg/>``：框架原生沉默；
     * 空内容：历史里什么都不留（个别渠道不接受空消息，请谨慎）。

设计约束（都是踩过的坑）：

* 只替换**文本节点**，绝不碰标签名与属性；代码围栏内不替换。
* 单遍替换（所有规则合成一个正则），因此 ``A→B`` 与 ``B→C`` 不会链式连改，
  也不会出现 ``\\1`` 这种替换模板注入。
* 部分命中时**整块删除** ``<msg>…</msg>``，绝不把块清空成 ``<msg></msg>``：
  框架的 ``add_message_ids`` 按 ``<msg>`` 下标贴 message_id，块数一变就会
  让后面所有消息的 id 错位。
* acc 提速器会「边写边发」，所以这里同时包一层它的 ``emit`` 并同步已发台账，
  保证替换后的文本不会被当成「没发过」而重复投递。
"""

from __future__ import annotations

import html
import json
import os
import random
import re
import zlib
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_escape

from core.chat.message_elements import Text
from core.chat.message_utils import KiraMessageBatchEvent, KiraMessageEvent, MessageChain
from core.plugin import BasePlugin, EventType, Priority, logger, on
from core.provider import LLMResponse

PLUGIN_ID = "output_word_replacer"
ACC_PLUGIN_ID = "kira_accelerator"

# 默认「重试」标签：未注册的根级标签，框架会静默忽略（不发送），
# 但它在历史里是非空的，模型能看出这一轮出了状况。
TOOL_NAME = "replacer_manage"
TOOL_DESC = (
    "管理输出改写器的替换项：查看/搜索、新增、修改、删除单个「原词/候选」，支持一次多个。"
    "候选留空（列表里的「原词/」）表示把该词删掉。默认 bot 只能改自己添加的项；"
    "配置里的项需要白名单用户在场或开启全量编辑。"
)
TOOL_PARAMS = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": ["list", "add", "update", "delete"],
                   "description": "list 查看/搜索；add 新增项；update 改某一项的候选；delete 删除某一项"},
        "items": {
            "type": "array",
            "description": "要操作的项，最多 50 个",
            "items": {
                "type": "object",
                "properties": {
                    "old": {"type": "string", "description": "原词（空格也算内容）"},
                    "replacement": {"type": "string",
                                    "description": "add/delete 的候选；update 时要改的旧候选。空字符串＝删除该词（显示为「原词/」）"},
                    "new_replacement": {"type": "string", "description": "update 时：改成这个新候选"},
                },
                "required": ["old", "replacement"],
            },
        },
        "query": {"type": "string", "description": "list 时按原词或候选搜索"},
        "limit": {"type": "integer", "description": "list 返回条数，默认 20，最大 100"},
    },
    "required": ["action"],
}

DEFAULT_COMMAND_PREFIXES = ["/rep", "/仇恨之书"]
DEFAULT_MESSAGES = {
    "msg_permission_denied": "你没有权限使用这个命令。",
    "msg_added": "已添加。",
    "msg_updated": "已修改。",
    "msg_deleted": "已删除。",
    "msg_exists": "这条替换已经存在。",
    "msg_not_found": "没有找到「{old}/{option}」这一项。",
    "msg_no_candidate": "请指定候选：{prefix} add 原词/候选",
    "msg_reset_confirm": "这会清空 bot 添加的项；确认请发 {prefix} reset confirm",
    "msg_reset_done": "bot 添加的项已清空。",
    "msg_list_title": "替换规则（共 {count} 条）",
    "msg_help": (
        "用法：\n"
        "{prefix} list [关键词]\n"
        "{prefix} add 原词/候选        例：星月/星师傅\n"
        "{prefix} add 原词/            例：星月/（把该词删掉）\n"
        "{prefix} del 原词/候选        例：星月/星师傅\n"
        "{prefix} reset confirm\n"
        "（/仇恨之书 同样可用）"
    ),
}
MAX_ITEMS_PER_CALL = 50

DEFAULT_PLACEHOLDER_TAG = "retry"
# 与已注册根标签撞名时的退路（本插件自己的前缀）。
FALLBACK_PLACEHOLDER_TAG = "owr_retry"

DEFAULT_FILTER_PATTERNS = [
    "Sorry, I haven't learned how to answer this question yet and cannot provide relevant information at this time.",
    "作为一个人工智能语言模型，我还没学习如何回答这个问题，您可以向我问一些其它的问题，我会尽力帮您解决的。",
    "The prompt could not be submitted. The prompt contains sensitive words that violate Google's "
    "[Generative AI Prohibited Use policy](https://policies.google.com/terms/generative-ai/use-policy). "
    "Try rephrasing the prompt. If you think this was an error, "
    "[send feedback](https://aistudio.google.com/docs/troubleshooting).",
]

# 标签切分用线性扫描（str.find），不要用 `<[^>]*>` 正则：
# 模型退化时可能吐出几万个没有闭合的 `<`，正则在每个位置都扫到结尾，
# 复杂度 O(n²)（实测 50KB 要 1.4 秒，足以卡住事件循环）。
def _iter_tag_spans(text: str):
    pos = 0
    length = len(text)
    while pos < length:
        start = text.find("<", pos)
        if start < 0:
            return
        end = text.find(">", start + 1)
        if end < 0:
            return
        yield start, end + 1
        pos = end + 1


def _strip_tags(text: str) -> str:
    out = []
    pos = 0
    for start, end in _iter_tag_spans(text):
        out.append(text[pos:start])
        pos = end
    out.append(text[pos:])
    return "".join(out)

# <msg> 扫描：开口（含自闭合）与任意定界符
_MSG_OPEN_RE = re.compile(r"<msg(?:\s[^>]*?)?(/?)>")
_MSG_ANY_RE = re.compile(r"<msg(?:\s[^>]*?)?(/?)>|</msg\s*>")

# 规则分隔符
_RULE_ARROWS = ("=>", "→")

# 标签名合法性
_TAG_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")


def _unescape_rule(text: str) -> str:
    """解析规则里的转义：``\\/`` → ``/``、``\\\\`` → ``\\``、``\\s`` → 空格。"""
    out = []
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "\\" and i + 1 < len(text):
            nxt = text[i + 1]
            if nxt in "/\\":
                out.append(nxt)
                i += 2
                continue
            if nxt == "s":
                out.append(" ")
                i += 2
                continue
        out.append(ch)
        i += 1
    return "".join(out)


MAX_OUTPUT_CHARS = 256 * 1024
MAX_RULES = 500
MAX_FILTERS = 200
MAX_REGEX_LEN = 500
MAX_REGEX_TEXT = 8000


def _split_rule(line: str) -> tuple[str | None, str | None]:
    """把一行规则拆成 (原词, 替换词)。替换词可以为空（=删除）。"""
    for arrow in _RULE_ARROWS:
        if arrow in line:
            old, new = line.split(arrow, 1)
            return _unescape_rule(old), _unescape_rule(new)

    # 斜杠：只认第一个**未转义**的 /
    i = 0
    while i < len(line):
        ch = line[i]
        if ch == "\\" and i + 1 < len(line):
            i += 2
            continue
        if ch == "/":
            return _unescape_rule(line[:i]), _unescape_rule(line[i + 1:])
        i += 1
    return None, None


def _drop_stale_hooks() -> None:
    """热重载护栏：清掉上一次导入本模块时留下的钩子登记。

    KiraAI 3.4.0 的 reload 路径（prepare_plugin_reload → terminate）只把
    EventHandler 从 event_handler_reg 里摘掉，**不会**清
    ``registry._plugin_components[plugin_id].hooks``；模块重新导入时装饰器
    又追加一份，于是每热更一次，同一个钩子就多执行一次（实测 2→4→6）。

    这里只清理「本插件 id 下、handler.__module__ 等于本模块」的条目，
    不碰别的插件；任何异常都静默跳过，最坏情况退回框架原行为。
    """
    module_name = __name__
    try:
        from core.plugin import registry
        comp = registry._plugin_components.get(PLUGIN_ID)
        if comp is not None and comp.hooks:
            comp.hooks[:] = [
                h for h in comp.hooks
                if getattr(h.handler, "__module__", "") != module_name
            ]
    except Exception:
        logger.debug("[输出改写器] 组件钩子清理跳过", exc_info=True)

    try:
        from core.plugin.handlers import event_handler_reg
        for event_type in EventType:
            registered = event_handler_reg.get_handlers(event_type)
            stale = [h for h in registered
                     if getattr(h.handler, "__module__", "") == module_name]
            for hook in stale:
                event_handler_reg.del_handler(hook)
    except Exception:
        logger.debug("[输出改写器] 事件钩子清理跳过", exc_info=True)


_drop_stale_hooks()


class OutputRewriterPlugin(BasePlugin):
    def __init__(self, ctx, cfg: dict):
        super().__init__(ctx, cfg)
        cfg = cfg if isinstance(cfg, dict) else {}

        self.enabled = bool(cfg.get("enabled", True))

        # ---- 规则（replacements + tool_rules，合并去重）----
        self._cfg: dict = dict(cfg)
        self._config_rules, self._config_comments = self._parse_rules_with_comments(
            cfg.get("replacements", []))
        self._tool_rules, self._tool_comments = self._parse_rules_with_comments(
            cfg.get("tool_rules", []))
        self._config_path: Path | None = None
        self.rules: dict[str, list[str]] = {}
        self._has_deletions = False
        self._has_multi = False
        self._rule_pattern = None
        self._rebuild_rules()

        # ---- 运行时管理（工具 / 命令）----
        self.tools_enabled = bool(cfg.get("tools_enabled", False))
        self.tool_allowed_users = [str(x).strip() for x in (cfg.get("tool_allowed_users") or []) if str(x).strip()]
        self.whitelist_natural_full = bool(cfg.get("whitelist_natural_full", True))
        self.bot_can_edit_all = bool(cfg.get("bot_can_edit_all", False))
        self.commands_enabled = bool(cfg.get("commands_enabled", False))
        self.command_allowed_users = [str(x).strip() for x in (cfg.get("command_allowed_users") or []) if str(x).strip()]
        raw_prefixes = cfg.get("command_prefixes")
        if raw_prefixes is None:
            raw_prefixes = DEFAULT_COMMAND_PREFIXES
        self.command_prefixes = [str(x) for x in raw_prefixes if str(x).strip()] or list(DEFAULT_COMMAND_PREFIXES)
        self.forward_list = bool(cfg.get("forward_list", True))
        try:
            self.forward_threshold = int(cfg.get("forward_threshold", 0) or 0)
        except (TypeError, ValueError):
            self.forward_threshold = 0
        try:
            self.forward_node_max_chars = int(cfg.get("forward_node_max_chars", 800) or 800)
        except (TypeError, ValueError):
            self.forward_node_max_chars = 800
        self._tool_registered = False

        # ---- 无意义回复过滤 ----
        self.filter_enabled = bool(cfg.get("filter_enabled", False))
        self.filter_match = str(cfg.get("filter_match", "严格（逐字）"))
        self._loose = self.filter_match.startswith("宽松")
        raw_patterns = cfg.get("filter_patterns")
        if raw_patterns is None:
            # 配置文件里没这个键时（首次安装/旧配置），用内置的三条兜底
            raw_patterns = DEFAULT_FILTER_PATTERNS
        self._patterns, self._regexes = self._parse_filters(raw_patterns)
        self.placeholder_mode = str(cfg.get("filter_placeholder", "自定义标签"))
        self.placeholder_tag_raw = str(cfg.get("filter_placeholder_tag", "") or "")
        self.placeholder_fallback_raw = str(cfg.get("filter_placeholder_fallback_tag", "") or "")
        # 两级标签都撞名时是否退回 <msg/>；默认关（不自动改变用户配置的标签）
        self.placeholder_msg_fallback = bool(cfg.get("filter_placeholder_msg_fallback", False))
        # 同句出现多次原词时：True=每次独立随机（可能出现多个名字），False=每句只选一个
        self.per_occurrence = bool(cfg.get("random_per_occurrence", True))
        self._warned_placeholder: set[tuple] = set()
        self._oversize_warned = False

        # 已注册标签缓存（避免自定义占位标签撞上真正的根级标签）
        self._root_tags: set[str] = set()
        self._msg_tags: set[str] = set()

        # acc 协同只保存「自己挂上去的那一层」。
        # _acc_active：terminate 后置 False。即使旧包装还夹在别的插件的闭包里，
        # 它也会退化成直通，不会继续套用旧规则。
        self._acc_instance = None
        self._acc_original = None
        self._acc_active = True

    # ================= 运行时规则（工具 / 命令） =================

    def _rebuild_rules(self) -> None:
        """把 replacements 与 tool_rules 合并成当前生效的规则表（去重，无覆盖）。"""
        merged: dict[str, list[str]] = {}
        for source in (self._config_rules, self._tool_rules):
            for old, options in source.items():
                bucket = merged.setdefault(old, [])
                for option in options:
                    if option not in bucket:
                        bucket.append(option)
        self.rules = merged
        self._has_deletions = any("" in values for values in merged.values())
        self._has_multi = any(len(values) > 1 for values in merged.values())
        self._rule_pattern = None
        if merged:
            ordered = sorted(merged, key=len, reverse=True)
            self._rule_pattern = re.compile("|".join(re.escape(k) for k in ordered))

    @staticmethod
    def _escape_rule_part(value: str) -> str:
        return value.replace("\\", "\\\\").replace("/", "\\/")

    def _rule_lines(self, mapping: dict[str, list[str]], comments: list[str] | None = None) -> list[str]:
        lines = list(comments or [])
        for old, options in mapping.items():
            for option in options:
                lines.append(f"{self._escape_rule_part(old)}/{self._escape_rule_part(option)}")
        return lines

    def _resolve_config_path(self) -> Path | None:
        try:
            from core.utils.path_utils import get_config_path
            return Path(get_config_path()) / "plugins" / f"{PLUGIN_ID}.json"
        except Exception:
            return None

    def _save_lists(self) -> None:
        self._cfg["replacements"] = self._rule_lines(self._config_rules, self._config_comments)
        self._cfg["tool_rules"] = self._rule_lines(self._tool_rules, self._tool_comments)
        path = self._config_path
        if path is not None:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_name(path.name + ".tmp")
                tmp.write_text(json.dumps(self._cfg, ensure_ascii=False, indent=4), encoding="utf-8")
                os.replace(tmp, path)
            except Exception:
                logger.warning("[输出改写器] 配置写回失败", exc_info=True)
        mgr = getattr(self.ctx, "plugin_mgr", None) if self.ctx is not None else None
        if mgr is not None:
            try:
                mgr.plugin_configs[PLUGIN_ID] = dict(self._cfg)
            except Exception:
                logger.debug("[输出改写器] 同步插件配置失败", exc_info=True)

    def _batch_senders(self, event) -> set[str]:
        senders: set[str] = set()
        for message in (getattr(event, "messages", None) or []):
            if getattr(message, "is_notice", False):
                continue
            sender = getattr(message, "sender", None)
            uid = getattr(sender, "user_id", None) if sender is not None else None
            if uid is not None:
                senders.add(str(uid))
        return senders

    def _tool_allowed(self, event) -> bool:
        if not self.tools_enabled:
            return False
        if not self.tool_allowed_users:
            return True
        return bool(self._batch_senders(event) & set(self.tool_allowed_users))

    def _full_permission(self, event) -> bool:
        if self.bot_can_edit_all:
            return True
        if not self.whitelist_natural_full:
            return False
        if not self.tool_allowed_users:
            return True
        return bool(self._batch_senders(event) & set(self.tool_allowed_users))

    @staticmethod
    def _command_sender(event) -> str:
        message = getattr(event, "message", None)
        sender = getattr(message, "sender", None) if message is not None else None
        uid = getattr(sender, "user_id", None) if sender is not None else None
        return str(uid) if uid is not None else ""

    def _command_allowed(self, sender: str) -> bool:
        if not self.command_allowed_users:
            return True
        return sender in self.command_allowed_users

    def _locate(self, old: str, option: str) -> tuple[bool, bool]:
        return (option in self._config_rules.get(old, []),
                option in self._tool_rules.get(old, []))

    def _add_item(self, old: str, option: str, *, to_config: bool) -> str:
        old, option = str(old), str(option)
        if not old:
            return "invalid"
        in_config, in_tool = self._locate(old, option)
        if in_config or in_tool:
            return "exists"
        target = self._config_rules if to_config else self._tool_rules
        target.setdefault(old, []).append(option)
        self._rebuild_rules()
        self._save_lists()
        return "ok"

    def _update_item(self, old: str, option: str, new_option: str, *, full: bool) -> str:
        old, option, new_option = str(old), str(option), str(new_option)
        in_config, in_tool = self._locate(old, option)
        if not in_config and not in_tool:
            return "not_found"
        if in_config and not full:
            return "denied"
        if option == new_option:
            return "same"
        if in_config:
            remaining = [x for x in self._config_rules.get(old, []) if x != option]
            if remaining:
                self._config_rules[old] = remaining
            else:
                self._config_rules.pop(old, None)
        if in_tool:
            remaining = [x for x in self._tool_rules.get(old, []) if x != option]
            if remaining:
                self._tool_rules[old] = remaining
            else:
                self._tool_rules.pop(old, None)
        new_in_config, new_in_tool = self._locate(old, new_option)
        if not new_in_config and not new_in_tool:
            target = self._config_rules if in_config else self._tool_rules
            target.setdefault(old, []).append(new_option)
        self._rebuild_rules()
        self._save_lists()
        return "merged" if (new_in_config or new_in_tool) else "ok"

    def _delete_item(self, old: str, option: str, *, full: bool) -> str:
        old, option = str(old), str(option)
        in_config, in_tool = self._locate(old, option)
        if not in_config and not in_tool:
            return "not_found"
        if in_config and not full:
            return "denied"
        if in_config:
            remaining = [x for x in self._config_rules.get(old, []) if x != option]
            if remaining:
                self._config_rules[old] = remaining
            else:
                self._config_rules.pop(old, None)
        if in_tool:
            remaining = [x for x in self._tool_rules.get(old, []) if x != option]
            if remaining:
                self._tool_rules[old] = remaining
            else:
                self._tool_rules.pop(old, None)
        self._rebuild_rules()
        self._save_lists()
        return "ok"

    def _format_rule_list(self, query: str = "", limit: int = 20) -> str:
        q = (query or "").strip().lower()
        rows: list[str] = []
        total = 0
        for old, options in self.rules.items():
            if q and q not in old.lower() and not any(q in o.lower() for o in options):
                continue
            total += 1
            if len(rows) >= limit:
                continue
            cells = []
            for option in options:
                in_config, in_tool = self._locate(old, option)
                source = "配置＋bot" if (in_config and in_tool) else ("配置" if in_config else "bot")
                shown = "/" if option == "" else option
                cells.append(f"{shown}［{source}］")
            rows.append(f"{old} → {'、'.join(cells)}")
        if total == 0:
            return "没有匹配的替换项。" if q else "当前没有替换项。"
        head = self._msg("msg_list_title", count=total) + "；「原词/」表示删掉该词。"
        more = f"\n…还有 {total - len(rows)} 条，可用 query 搜索。" if total > len(rows) else ""
        return head + "\n" + "\n".join(rows) + more

    def _msg(self, key: str, **fmt: Any) -> str:
        text = ""
        section = self._cfg.get("messages")
        if isinstance(section, dict):
            text = str(section.get(key) or "")
        if not text:
            text = DEFAULT_MESSAGES.get(key, "")
        for name, value in fmt.items():
            text = text.replace("{" + name + "}", str(value))
        return text

    async def _tool_manage(self, event=None, action=None, items=None, query=None, limit=None, **_):
        if event is None:
            return "缺少会话上下文，无法操作替换项。"
        if not self.tools_enabled:
            return "替换项管理工具未启用。"
        if not self._tool_allowed(event):
            return "当前这一轮没有白名单用户，无法操作替换项。"
        action = str(action or "").strip().lower()
        if action == "list":
            try:
                count = int(limit or 20)
            except (TypeError, ValueError):
                count = 20
            return self._format_rule_list(str(query or ""), max(1, min(100, count)))
        if action not in ("add", "update", "delete"):
            return "action 必须是 list / add / update / delete。"
        if isinstance(items, str):
            try:
                items = json.loads(items)
            except Exception:
                items = None
        if isinstance(items, dict):
            items = [items]
        if not isinstance(items, list) or not items:
            return "缺少 items。"
        full = self._full_permission(event)
        added = existed = updated = merged = deleted = missing = denied = 0
        for entry in items[:MAX_ITEMS_PER_CALL]:
            if not isinstance(entry, dict):
                missing += 1
                continue
            old = str(entry.get("old") or "")
            if "replacement" not in entry:
                missing += 1
                continue
            option = entry.get("replacement")
            if option is None:
                missing += 1
                continue
            option = str(option)
            if action == "add":
                result = self._add_item(old, option, to_config=False)
                if result == "ok":
                    added += 1
                elif result == "exists":
                    existed += 1
                else:
                    missing += 1
            elif action == "update":
                new_option = entry.get("new_replacement")
                if new_option is None:
                    missing += 1
                    continue
                result = self._update_item(old, option, str(new_option), full=full)
                if result == "ok":
                    updated += 1
                elif result == "merged":
                    updated += 1
                    merged += 1
                elif result == "denied":
                    denied += 1
                elif result == "same":
                    existed += 1
                else:
                    missing += 1
            else:
                result = self._delete_item(old, option, full=full)
                if result == "ok":
                    deleted += 1
                elif result == "denied":
                    denied += 1
                else:
                    missing += 1
        if action == "add":
            parts = [f"已新增 {added} 项"]
            if existed:
                parts.append(f"{existed} 项已存在")
            if missing:
                parts.append(f"{missing} 项无效")
        elif action == "update":
            parts = [f"已修改 {updated} 项"]
            if merged:
                parts.append(f"{merged} 项与已有候选合并")
            if missing:
                parts.append(f"{missing} 项未找到")
            if denied:
                parts.append(f"{denied} 项无权限")
        else:
            parts = [f"已删除 {deleted} 项"]
            if missing:
                parts.append(f"{missing} 项未找到")
            if denied:
                parts.append(f"{denied} 项无权限")
        return "；".join(parts) + "。"

    def _extract_text(self, event) -> str:
        try:
            return "".join(elem.text for elem in event.message.chain if isinstance(elem, Text)).strip()
        except Exception:
            return ""

    async def _reply(self, sid: str, text: str) -> None:
        if not sid or not text or self.ctx is None:
            return
        try:
            await self.ctx.message_processor.send_message_chain(
                session=sid, chain=MessageChain([Text(text)]))
        except Exception:
            logger.exception("[输出改写器] 命令回复失败")

    def _chunk_text(self, text: str, limit: int) -> list[str]:
        if limit <= 0 or len(text) <= limit:
            return [text]
        return [text[i:i + limit] for i in range(0, len(text), limit)]

    @staticmethod
    def _forward_node(text: str, name: str, uin: str, fmt: int = 0) -> dict:
        try:
            uid = int(uin)
        except (TypeError, ValueError):
            uid = uin
        variants = [
            {"type": "node", "data": {"name": name, "uin": uin, "content": text}},
            {"type": "node", "data": {"name": name, "uin": uin,
                                      "content": [{"type": "text", "data": {"text": text}}]}},
            {"type": "node", "data": {"user_id": uid, "nickname": name,
                                      "content": [{"type": "text", "data": {"text": text}}]}},
        ]
        return variants[fmt % len(variants)]

    async def _send_forward(self, event, lines: list[str]) -> bool:
        if not lines or self.ctx is None:
            return False
        try:
            adapter = self.ctx.adapter_mgr.get_adapter(event.adapter.name)
            client = adapter.get_client() if adapter is not None else None
        except Exception:
            return False
        if client is None or not hasattr(client, "send_action"):
            return False
        platform = str(getattr(getattr(event, "adapter", None), "platform", "") or "").lower()
        if platform != "qq":
            return False
        session = getattr(event, "session", None)
        is_group = getattr(session, "session_type", "") == "gm"
        raw_id = getattr(session, "session_id", "")
        try:
            target_id = int(raw_id)
        except (TypeError, ValueError):
            target_id = raw_id
        self_id = str(getattr(event, "self_id", "") or "")
        nick = ""
        try:
            nick = str(getattr(event.bot, "nickname", "") or "")
        except Exception:
            nick = ""
        if not nick:
            nick = "bot"
        chunks: list[str] = []
        for line in lines:
            chunks.extend(self._chunk_text(line, self.forward_node_max_chars))
        if is_group:
            plan = [("send_group_forward_msg", "group_id", 0),
                    ("send_group_forward_msg", "group_id", 1),
                    ("send_group_forward_msg", "group_id", 2),
                    ("send_forward_msg", "group_id", 0)]
        else:
            plan = [("send_private_forward_msg", "user_id", 0),
                    ("send_private_forward_msg", "user_id", 1),
                    ("send_private_forward_msg", "user_id", 2),
                    ("send_forward_msg", "user_id", 0)]
        try:
            import inspect
            has_timeout = "timeout" in inspect.signature(client.send_action).parameters
        except Exception:
            has_timeout = False
        for action, id_key, fmt in plan:
            nodes = [self._forward_node(chunk, nick, self_id, fmt) for chunk in chunks]
            params = {id_key: target_id, "messages": nodes}
            try:
                if has_timeout:
                    response = await client.send_action(action, params, timeout=60)
                else:
                    response = await client.send_action(action, params)
            except Exception:
                continue
            if isinstance(response, dict):
                if response.get("status") == "failed":
                    continue
                if response.get("retcode") not in (None, 0):
                    continue
            return True
        return False

    async def _send_list(self, event, sid: str, text: str) -> None:
        if not text:
            return
        if not self.forward_list:
            await self._reply(sid, text)
            return
        if self.forward_threshold > 0 and len(text) < self.forward_threshold:
            await self._reply(sid, text)
            return
        if await self._send_forward(event, text.splitlines()):
            return
        await self._reply(sid, text)

    def _register_tool(self) -> None:
        try:
            tool_mgr = getattr(self.ctx, "tool_mgr", None) if self.ctx is not None else None
            if tool_mgr is None:
                return
            tool_mgr.register_tool(name=TOOL_NAME, description=TOOL_DESC,
                                   parameters=TOOL_PARAMS, func=self._tool_manage)
            self._tool_registered = True
        except Exception:
            logger.exception("[输出改写器] 管理工具注册失败")

    def _remove_stale_tool(self) -> None:
        """工具关闭时清掉可能残留的旧注册（例如旧实例未正常卸载）。"""
        try:
            tool_mgr = getattr(self.ctx, "tool_mgr", None) if self.ctx is not None else None
            if tool_mgr is not None:
                tool_mgr.unregister_tool(TOOL_NAME)
        except Exception:
            logger.debug("[输出改写器] 清理残留工具失败", exc_info=True)

    def _unregister_tool(self) -> None:
        if not self._tool_registered:
            return
        try:
            tool_mgr = getattr(self.ctx, "tool_mgr", None) if self.ctx is not None else None
            if tool_mgr is not None:
                tool_mgr.unregister_tool(TOOL_NAME)
        except Exception:
            logger.debug("[输出改写器] 管理工具卸载失败", exc_info=True)
        self._tool_registered = False

    @on.im_message(priority=Priority.HIGH)
    async def handle_command(self, event: KiraMessageEvent, *_):
        if not self.commands_enabled:
            return
        if getattr(event, "is_notice", False):
            return
        text = self._extract_text(event)
        if not text:
            return
        prefix_used = ""
        rest_text = ""
        for prefix in self.command_prefixes:
            if not prefix:
                continue
            if text.lower().startswith(prefix.lower()):
                rest = text[len(prefix):]
                if rest and not rest[0].isspace():
                    continue
                prefix_used = prefix
                rest_text = rest
                break
        if not prefix_used:
            return
        event.discard(force=True)
        event.stop()

        sid = getattr(getattr(event, "session", None), "sid", "") or ""
        sender = self._command_sender(event)
        if not sender:
            return
        if not self._command_allowed(sender):
            await self._reply(sid, self._msg("msg_permission_denied"))
            return

        rest = rest_text.lstrip()
        cmd, _, arg = rest.partition(" ")
        cmd = cmd.lower()
        if cmd in ("", "help", "?"):
            await self._reply(sid, self._msg("msg_help", prefix=prefix_used))
            return
        if cmd == "list":
            await self._send_list(event, sid, self._format_rule_list(arg.strip(), 100000))
            return
        if cmd == "reset":
            if arg.strip().lower() != "confirm":
                await self._reply(sid, self._msg("msg_reset_confirm", prefix=prefix_used))
                return
            self._tool_rules = {}
            self._rebuild_rules()
            self._save_lists()
            await self._reply(sid, self._msg("msg_reset_done"))
            return
        if cmd in ("add", "del", "delete", "remove"):
            old, new = _split_rule(arg)
            if old is None or new is None:
                await self._reply(sid, self._msg("msg_no_candidate", prefix=prefix_used))
                return
            if cmd == "add":
                result = self._add_item(old, new, to_config=True)
                await self._reply(sid, self._msg("msg_added") if result == "ok"
                                  else self._msg("msg_exists"))
            else:
                result = self._delete_item(old, new, full=True)
                if result == "ok":
                    await self._reply(sid, self._msg("msg_deleted"))
                else:
                    await self._reply(sid, self._msg("msg_not_found", old=old, option=new))
            return
        await self._reply(sid, self._msg("msg_help", prefix=prefix_used))

    # ================= 配置解析 =================

    @staticmethod
    def _parse_rules_with_comments(raw: Any) -> tuple[dict[str, list[str]], list[str]]:
        mapping = OutputRewriterPlugin._parse_rules(raw)
        comments: list[str] = []
        if isinstance(raw, list):
            for item in raw:
                if isinstance(item, str):
                    line = item.strip("\r\n")
                    if line.lstrip().startswith("#"):
                        comments.append(line)
        return mapping, comments

    @staticmethod
    def _parse_rules(raw: Any) -> dict[str, list[str]]:
        mapping: dict[str, list[str]] = {}
        if not isinstance(raw, list):
            if raw:
                logger.warning("[输出改写器] replacements 必须是列表，已忽略当前值")
            return mapping
        for item in raw:
            if len(mapping) >= MAX_RULES:
                logger.warning("[输出改写器] 替换规则超过 %d 条，其余已忽略", MAX_RULES)
                break
            if not isinstance(item, str):
                logger.warning("[输出改写器] 跳过非字符串规则: %r", item)
                continue
            # ★ 空格是规则内容的一部分：只去掉换行符，不做 strip
            line = item.strip("\r\n")
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            old, new = _split_rule(line)
            if old is None:
                logger.warning("[输出改写器] 规则缺少分隔符（用 / 、=> 或 →）: %r", line)
                continue
            if not old:
                logger.warning("[输出改写器] 规则原词为空，已跳过: %r", line)
                continue
            mapping.setdefault(old, [])
            value = new or ""
            if value not in mapping[old]:
                mapping[old].append(value)
        if any(len(values) > 1 for values in mapping.values()):
            logger.info("[输出改写器] 同一原词配置了多个替换：默认每次出现独立随机")
        return mapping

    def _parse_filters(self, raw: Any) -> tuple[set[str], list[re.Pattern]]:
        patterns: set[str] = set()
        regexes: list[re.Pattern] = []
        if not isinstance(raw, list):
            if raw:
                logger.warning("[输出改写器] filter_patterns 必须是列表，已忽略当前值")
            return patterns, regexes
        for item in raw:
            if len(patterns) + len(regexes) >= MAX_FILTERS:
                logger.warning("[输出改写器] 过滤模板超过 %d 条，其余已忽略", MAX_FILTERS)
                break
            if not isinstance(item, str):
                continue
            line = item.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("re:"):
                pattern = line[3:].strip()
                if len(pattern) > MAX_REGEX_LEN:
                    logger.warning("[输出改写器] 正则模板过长（>%d），已跳过", MAX_REGEX_LEN)
                    continue
                try:
                    regexes.append(re.compile(pattern))
                except re.error as exc:
                    logger.warning("[输出改写器] 正则模板无效，已跳过: %r (%s)", line, exc)
                continue
            patterns.add(self._normalize(line))
        return patterns, regexes

    # ================= 归一化 / 匹配 =================

    @staticmethod
    def _visible(block: str) -> str:
        """取出可见文本：去标签、反转义、空白压成单空格。

        严格模式只做到这里 —— 大小写、标点、引号、链接都属于内容，
        不做任何"宽容"处理，避免误伤正常回复。
        """
        text = _strip_tags(block or "")
        text = html.unescape(text)
        return re.sub(r"\s+", " ", text).strip()

    def _normalize(self, text: str) -> str:
        text = self._visible(text)
        if not self._loose:
            return text
        # 宽松模式（需用户显式开启）：只在"同一个字符的不同写法"上让步
        text = (
            text.replace("’", "'").replace("‘", "'").replace("ʼ", "'")
            .replace("“", '"').replace("”", '"')
        )
        text = re.sub(r"\[([^\]]*)\]\((?:https?://)?[^)]*\)", r"\1", text)
        text = re.sub(r"https?://\S+", " ", text)
        text = text.lower()
        text = re.sub(r"\s+", " ", text).strip()
        text = re.sub(r"\(\s*\)|（\s*）", "", text)
        return text.strip("。．.!！?？,，、;；:：…~～ ")

    def _matches_canned(self, text: str) -> bool:
        return self._matches_normalized(self._normalize(text))

    def _matches_normalized(self, probe: str) -> bool:
        if not probe:
            return False
        if probe in self._patterns:
            return True
        if len(probe) > MAX_REGEX_TEXT:
            return False
        for regex in self._regexes:
            try:
                if regex.fullmatch(probe):
                    return True
            except Exception:
                logger.debug("[输出改写器] 正则匹配异常（忽略）", exc_info=True)
        return False

    # ================= 文本改写 =================

    def _replace_segment(self, seg: str, rng: random.Random, salt: int) -> str:
        """在一个纯文本片段里做单遍替换。

        先在**反转义后**的文本上匹配（这样规则里的 ``&``、``<`` 和用户看到的
        字符一致，也不会把 ``&amp;`` 里的 ``amp`` 当成正文改掉），命中后再统一
        转义回去。没命中就原样返回，绝不动已有的实体写法。
        """
        if not seg:
            return seg
        decoded = html.unescape(seg)

        def _sub(match: re.Match) -> str:
            old = match.group(0)
            options = self.rules[old]
            if len(options) == 1:
                return options[0]
            if self.per_occurrence:
                return rng.choice(options)          # 每次出现独立随机
            # 每轮只选一个：由 salt + 原词决定，所有块/所有遍数结果一致
            index = (zlib.crc32(old.encode("utf-8", "surrogatepass")) ^ salt) % len(options)
            return options[index]

        new = self._rule_pattern.sub(_sub, decoded)
        if new == decoded:
            return seg
        return xml_escape(new)

    def _rewrite_plain(self, text: str, rng: random.Random, salt: int) -> str:
        """纯文本片段内做单遍替换；代码围栏内保持原样。"""
        if not self._rule_pattern or not text:
            return text
        if "```" not in text:
            return self._replace_segment(text, rng, salt)
        parts = text.split("```")
        for i in range(0, len(parts), 2):
            parts[i] = self._replace_segment(parts[i], rng, salt)
        return "```".join(parts)

    def _rewrite_fragment(self, text: str, rng: random.Random, salt: int) -> str:
        """对一个片段做标签栈感知的替换（标签名/属性/功能标签值不动）。"""
        out: list[str] = []
        stack: list[str] = []
        pos = 0
        for start, end in _iter_tag_spans(text):
            chunk = text[pos:start]
            if chunk and (not stack or stack[-1] == "text"):
                out.append(self._rewrite_plain(chunk, rng, salt))
            else:
                out.append(chunk)

            token = text[start:end]
            out.append(token)
            pos = end

            if token.startswith("</"):
                if not stack:
                    # 退化输入（成千上万个孤立 </msg>）时省掉标签名解析
                    continue
                name = token[2:].strip(">").strip().split()[0] if token[2:].strip(">").strip() else ""
                name = name.lower()
                for i in range(len(stack) - 1, -1, -1):
                    if stack[i] == name:
                        del stack[i:]
                        break
            elif token.startswith("<!") or token.startswith("<?"):
                continue
            elif token.endswith("/>"):
                continue
            else:
                name = token[1:].strip(">").strip().split()[0] if token[1:].strip(">").strip() else ""
                stack.append(name.lower())

        tail = text[pos:]
        if tail and (not stack or stack[-1] == "text"):
            out.append(self._rewrite_plain(tail, rng, salt))
        else:
            out.append(tail)
        return "".join(out)

    def _rewrite_text_nodes(self, xml_text: str, seed: int | None = None) -> str:
        """按 ``<msg>`` 块分别改写；同一个块用固定种子，保证多遍处理结果一致。

        为什么按块：acc 抢发的段、已发台账、最终 text_response 会分别走三次改写，
        只有"同一个块文本 + 同一个种子"才能得到完全相同的结果，剥离才锚得上。
        """
        if not self._rule_pattern or not xml_text:
            return xml_text
        # 没有「同一原词多替换」时不需要随机：整段快路径（零额外开销）
        if not self._has_multi:
            return self._rewrite_fragment(xml_text, random.Random(0), 0)

        salt = seed if seed is not None else random.getrandbits(32)
        # 非 acc 路径：整段一个随机源即可；acc 需要按 <msg> 块播种，
        # 保证抢发段 / 台账 / 最终正文三遍得到完全相同的结果
        if seed is None:
            return self._rewrite_fragment(xml_text, random.Random(salt), salt)

        out: list[str] = []
        for _is_msg, piece in self._split_msg_blocks(xml_text, keep_gaps=True):
            if not piece:
                continue
            mix = (zlib.crc32(piece.encode("utf-8", "surrogatepass")) ^ (salt & 0xFFFFFFFF)) & 0xFFFFFFFF
            out.append(self._rewrite_fragment(piece, random.Random(mix), salt))
        return "".join(out)

    # ================= 过滤器 =================

    @staticmethod
    def _split_msg_blocks(text: str, keep_gaps: bool = False) -> list[tuple[bool, str]]:
        """按深度配对切出 ``<msg>`` 块与散段，顺序保持。

        keep_gaps=True 时保留块之间的空白（改写路径需要逐字节保真）。
        """
        segments: list[tuple[bool, str]] = []
        pos = 0
        length = len(text)
        while pos < length:
            match = _MSG_OPEN_RE.search(text, pos)
            if not match:
                tail = text[pos:]
                if tail and (keep_gaps or tail.strip()):
                    segments.append((False, tail))
                break
            if match.start() > pos:
                gap = text[pos:match.start()]
                if gap and (keep_gaps or gap.strip()):
                    segments.append((False, gap))
            if match.group(1) == "/":
                segments.append((True, match.group(0)))
                pos = match.end()
                continue
            depth = 1
            scan = match.end()
            closed = False
            while depth > 0:
                nxt = _MSG_ANY_RE.search(text, scan)
                if not nxt:
                    break
                if nxt.group(0).startswith("</"):
                    depth -= 1
                    if depth == 0:
                        segments.append((True, text[match.start():nxt.end()]))
                        pos = nxt.end()
                        closed = True
                        break
                elif nxt.group(1) == "/":
                    pass
                else:
                    depth += 1
                scan = nxt.end()
            if not closed:
                segments.append((True, text[match.start():]))
                pos = length
        return segments

    @staticmethod
    def _block_is_empty(block: str) -> bool:
        """``<msg>`` 是否「有 text 子元素、但全被替换成空」——这种块会发空气泡。

        注意：``<msg/>`` / ``<msg></msg>`` 本身就不产出消息（框架解析为 0 条），
        属于模型自己写的合法沉默，**不能删**；只有带 ``<text>`` 且内容为空的块
        才需要整块丢弃（否则 ``Text("")`` 照样会被发出去）。

        这里用字符串检查而不是 ET 解析：删除型规则会逐块调用，1000 条消息时
        ET 解析要十几毫秒，字符串检查只要 1~2ms。
        """
        if "<text" not in block:
            return False
        if _strip_tags(block).strip():
            return False
        for start, end in _iter_tag_spans(block):
            token = block[start:end]
            if token.startswith("</"):
                body = token[2:].strip(">").strip()
            elif token.endswith("/>"):
                body = token[1:].strip(">").strip("/ ").strip()
            else:
                body = token[1:].strip(">").strip()
            name = (body.split()[0] if body else "").lower()
            if name not in ("msg", "text"):
                return False
        return True

    @staticmethod
    def _sanitize_tag_name(raw: str) -> str:
        """从用户输入里取出标签名，容忍完整标签写法。

        ``<retry/>`` / ``<retry>`` / ``</retry>`` / ``retry`` / ``<retry x="1"/>``
        都会归一化成 ``retry``；含非法字符则返回空串（由调用方回落到默认值）。
        """
        value = (raw or "").strip()
        if not value:
            return ""
        if value.startswith("<"):
            # 完整标签：取尖括号里的名字，属性/自闭合/闭合斜杠都忽略
            value = value.lstrip("<").lstrip("/").strip()
            value = re.split(r"[\s/>]", value, maxsplit=1)[0]
        else:
            # 只写了名字：要求整个值就是合法名字（避免 "bad name!" 被截成 "bad"）
            value = value.strip("/").strip()
        return value if _TAG_NAME_RE.fullmatch(value or "") else ""

    def _resolve_placeholder(self) -> str:
        if self.placeholder_mode.startswith("空内容"):
            return ""
        if self.placeholder_mode.startswith("<msg"):
            return "<msg/>"

        name = self._sanitize_tag_name(self.placeholder_tag_raw) or DEFAULT_PLACEHOLDER_TAG

        # 只有**根级**注册标签会被框架当作 RootTagAction 执行；msg 级同名标签
        # 在根位置本来就会被忽略，不需要改名。
        if name not in self._root_tags:
            return f"<{name}/>"

        fallback = (
            self._sanitize_tag_name(self.placeholder_fallback_raw)
            or FALLBACK_PLACEHOLDER_TAG
        )
        if fallback not in self._root_tags:
            if ("fallback", name, fallback) not in self._warned_placeholder:
                self._warned_placeholder.add(("fallback", name, fallback))
                logger.warning(
                    "[输出改写器] 占位标签 <%s> 与已注册根标签冲突，改用 <%s>",
                    name, fallback,
                )
            return f"<{fallback}/>"

        if self.placeholder_msg_fallback:
            if ("msg", name, fallback) not in self._warned_placeholder:
                self._warned_placeholder.add(("msg", name, fallback))
                logger.warning(
                    "[输出改写器] 占位标签 <%s> 与备选 <%s> 都和根级标签撞名，按配置退回 <msg/>",
                    name, fallback,
                )
            return "<msg/>"

        # 默认不自动退回 <msg/>：仍然输出用户配置的备选标签。
        # 若它确实是某个根级标签，框架会执行它 —— 这是用户显式选择的结果，只告警。
        if ("keep", name, fallback) not in self._warned_placeholder:
            self._warned_placeholder.add(("keep", name, fallback))
            logger.warning(
                "[输出改写器] 占位标签 <%s> 与备选 <%s> 都和根级标签撞名；"
                "按配置不退回 <msg/>，仍输出 <%s>（同名根标签可能被执行）",
                name, fallback, fallback,
            )
        return f"<{fallback}/>"

    def _filter_or_placeholder(self, text: str, use_placeholder: bool = True) -> str:
        segments = self._split_msg_blocks(text)
        msg_blocks = [piece for is_msg, piece in segments if is_msg]
        if not msg_blocks:
            # 整段裸文本（模型忘了写 <msg>）：整条命中时同样要拦。
            # 带 root 标签的散段不会命中（_visible 会带上标签里的值），不会被误删。
            if use_placeholder and self._matches_normalized(self._normalize(text)):
                return self._resolve_placeholder()
            return text

        # 1) 整条回复（所有 <msg> 的可见文本拼起来）命中
        # 两条 msg 可能是同一句话被模型拆开的：空格拼接与直接拼接都试一次。
        # 每块只归一化一次，后面逐块判定直接复用（1000 条消息时省 2/3 开销）。
        probes = {i: self._normalize(piece) for i, (is_msg, piece) in enumerate(segments) if is_msg}
        joined_space = " ".join(probes.values())
        joined_raw = "".join(probes.values())
        if self._matches_normalized(joined_space) or self._matches_normalized(joined_raw):
            others = "".join(piece for is_msg, piece in segments if not is_msg)
            # 同时存在 root 标签时不再追加占位：两个裸块会让 xml 修复器把
            # 整段当"末尾散段"包进 <msg>，root 级标签会被降级（父级不符而失效）。
            if others.strip() or not use_placeholder:
                return others
            return self._resolve_placeholder()

        # 2) 逐块判定：命中整块删除（保持 <msg> 数与链数同步）
        kept: list[str] = []
        removed = 0
        remaining = 0
        for i, (is_msg, piece) in enumerate(segments):
            if is_msg and self._matches_normalized(probes.get(i, "")):
                removed += 1
                continue
            if is_msg:
                remaining += 1
            kept.append(piece)

        if not removed:
            return text
        if not remaining:
            others = "".join(piece for is_msg, piece in segments if not is_msg)
            if others.strip() or not use_placeholder:
                return others
            return self._resolve_placeholder()
        return "".join(kept)

    def _drop_empty_blocks(self, text: str) -> str:
        """删掉替换后已经空掉的 <msg>（否则会发出一条空气泡）。"""
        segments = self._split_msg_blocks(text)
        if not any(is_msg and self._block_is_empty(piece) for is_msg, piece in segments):
            return text
        return "".join(piece for is_msg, piece in segments if not (is_msg and self._block_is_empty(piece)))

    # ================= 主流程 =================

    @staticmethod
    def _is_parseable(text: str) -> bool:
        try:
            ET.fromstring(f"<root>{text}</root>")
            return True
        except Exception:
            return False

    def _transform(self, raw: str, *, allow_filter: bool = True, use_placeholder: bool = True,
                   seed: int | None = None) -> str:
        # 超大输出直接放弃改写：宁可这一轮不替换，也不让事件循环长时间被占住。
        if len(raw) > MAX_OUTPUT_CHARS:
            if not self._oversize_warned:
                self._oversize_warned = True
                logger.warning("[输出改写器] 输出过大（%d 字符），跳过改写（后续同类只记 debug）", len(raw))
            else:
                logger.debug("[输出改写器] 输出过大（%d 字符），跳过改写", len(raw))
            return raw
        # ★ 先过滤、后替换：过滤必须对着模型的原文判定。
        #   否则一条「回答→答复」的替换规则会把罐头话术改掉，滤网永远不命中。
        text = raw
        if self.filter_enabled and allow_filter:
            text = self._filter_or_placeholder(text, use_placeholder=use_placeholder)

        if self._rule_pattern:
            new = self._rewrite_text_nodes(text, seed)
            if new != text and self._has_deletions:
                # 只有「删除型规则」真的可能把某个 <msg> 的 text 掏空；
                # 普通替换不可能让非空文本变空，省掉逐块解析。
                new = self._drop_empty_blocks(new)
            text = new
        return text

    @on.llm_request(priority=Priority.LOW)
    async def cache_registered_tags(self, event, req, tag_set, *_):
        """缓存已注册标签名，供自定义占位标签撞名检测。

        acc 的引擎工厂是在请求发出时创建的，所以协同必须在这里挂，
        否则要等到下一轮才生效。
        """
        self._try_attach_acc()
        try:
            self._root_tags = {t.name for t in tag_set.get_all_root()}
            self._msg_tags = {t.name for t in tag_set.get_all()}
        except Exception:
            logger.debug("[输出改写器] 标签缓存失败（忽略）", exc_info=True)

    @on.llm_response(priority=Priority.HIGH + 10)
    async def rewrite_response(self, event: KiraMessageBatchEvent, resp: LLMResponse, *_):
        if not self.enabled:
            return
        if not self._rule_pattern and not self.filter_enabled:
            return  # 什么都没配：零侵入，连 <msg/> 都不碰
        # 插件热重载/加载顺序变化后自动重挂 acc
        self._try_attach_acc()

        raw = getattr(resp, "text_response", "") or ""
        if not raw or getattr(resp, "status", "success") == "error":
            return

        try:
            # 带 tool_calls 的中间步只换词，不做"整条吞掉"——
            # 那会吞掉工具前的解说，甚至打断工具循环。
            # acc 抢发时已经选过的随机变体要沿用，否则正文与已发段对不上（会重复投递）
            seed = getattr(resp, "_owr_seed", None)
            new = self._transform(raw, allow_filter=not getattr(resp, "tool_calls", None),
                                  seed=seed)
        except Exception:
            logger.exception("[输出改写器] 改写异常，保持原文")
            return

        if new == raw:
            return
        if not self._is_parseable(new):
            if self._is_parseable(raw):
                logger.warning("[输出改写器] 改写结果不可解析，已回滚原文")
            else:
                # 原文本身就解析不了（模型写了裸 < 之类）：回滚即可，不当作本插件的错误
                logger.debug("[输出改写器] 原文不可解析，跳过本轮改写")
            return

        resp.text_response = new
        logger.debug("[输出改写器] 已改写本轮输出（%d → %d 字符）", len(raw), len(new))

    # ================= acc 提速器协同 =================

    @staticmethod
    def _splice_own_layers(node, depth: int = 0):
        """把链条里「上一代本插件」的包装层摘掉（最多向下找 6 层）。

        场景：本插件先包了 acc，随后别的插件（如 xml_修复器）又包在我们外面；
        这时本插件热重载，terminate 够不到最外层，旧层会留在别人的包装里，
        新实例再包一次就会变成「旧规则 + 新规则」两层。这里在挂载/卸载时
        沿已知的包装属性把带 ``_owr_owner`` 标记的旧层剪掉。
        """
        if node is None or depth > 6:
            return node
        for attr in ("_xtf_acc_original", "_owr_original", "_acc_original"):
            inner = getattr(node, attr, None)
            if inner is None:
                continue
            if getattr(inner, "_owr_owner", None) is not None:
                try:
                    setattr(node, attr, getattr(inner, "_owr_original", None))
                    logger.info("[输出改写器] 已摘掉上一代残留的 acc 包装层")
                except Exception:
                    logger.debug("[输出改写器] 摘除残留包装失败（忽略）", exc_info=True)
                return node
            OutputRewriterPlugin._splice_own_layers(inner, depth + 1)
        return node

    def _try_attach_acc(self) -> None:
        if not (self.enabled and (self._rule_pattern or self.filter_enabled)):
            return
        try:
            inst = self.ctx.get_plugin_inst(ACC_PLUGIN_ID)
        except Exception:
            return
        if inst is None:
            return
        current = getattr(inst, "_make_engine", None)
        if not callable(current):
            return
        if getattr(current, "_owr_owner", None) is self:
            self._acc_instance = inst
            self._acc_original = getattr(current, "_owr_original", None)
            return
        # 别人的包装层里可能还压着上一代本插件：先剪掉，避免新旧规则叠加
        current = self._splice_own_layers(current)
        if current is not getattr(inst, "_make_engine", None):
            inst._make_engine = current
        if self._acc_instance is inst:
            return  # 已有别的包装层，不重复叠加

        original = getattr(current, "_owr_original", current)

        def make_engine(request=None):
            if not self._acc_active or not self.enabled:
                return original(request)
            engine = original(request)
            try:
                self._instrument_engine(engine)
            except Exception:
                logger.exception("[输出改写器] acc 引擎协同异常（按原引擎放行）")
            return engine

        make_engine._owr_owner = self
        make_engine._owr_original = original
        inst._make_engine = make_engine
        self._acc_instance = inst
        self._acc_original = original
        logger.info("[输出改写器] 已接入 acc 抢发协同（替换 + 台账同步）")

    def _instrument_engine(self, engine) -> None:
        if getattr(engine, "_owr_instrumented", False):
            return
        salt = random.getrandbits(32)
        original_emit = getattr(engine, "emit", None)
        if callable(original_emit):
            async def emit_rewritten(seg):
                if not self.enabled or not self._acc_active:
                    return await original_emit(seg)
                try:
                    new = self._transform(seg, allow_filter=self.filter_enabled,
                                          use_placeholder=False, seed=salt)
                except Exception:
                    logger.exception("[输出改写器] acc 抢发段改写异常（按原段放行）")
                    return await original_emit(seg)
                if not new.strip():
                    # 整段被过滤：视为已消费但不投递，保住 acc 的防重复台账
                    return True
                return await original_emit(new)

            engine.emit = emit_rewritten

        previous = getattr(engine, "on_complete", None)

        def complete(resp):
            if not self._acc_active:
                if previous is not None:
                    previous(resp)
                return
            try:
                segs = resp.__dict__.get("_accel_early_sent_segments")
                if isinstance(segs, list):
                    # 与 text_response 用同一套变换（含同一组随机选择），
                    # 保证 strip_by_content 仍能锚定、不重复投递
                    resp.__dict__["_accel_early_sent_segments"] = [
                        self._transform(seg, allow_filter=self.filter_enabled,
                                        use_placeholder=False, seed=salt)
                        for seg in segs
                    ]
                resp.__dict__["_owr_seed"] = salt
            except Exception:
                logger.exception("[输出改写器] acc 台账同步异常（保留原台账）")
            if previous is not None:
                previous(resp)

        engine.on_complete = complete
        engine._owr_instrumented = True

    def _detach_acc(self) -> None:
        inst, original = self._acc_instance, self._acc_original
        if inst is not None and original is not None:
            try:
                if getattr(inst._make_engine, "_owr_owner", None) is self:
                    inst._make_engine = original
                else:
                    # 我们被别的插件包在里面：沿链条把本层剪掉
                    self._splice_own_layers(inst._make_engine)
            except Exception:
                logger.debug("[输出改写器] acc 协同卸载跳过", exc_info=True)
        self._acc_active = False
        self._acc_instance = self._acc_original = None

    # ================= 生命周期 =================

    async def initialize(self):
        self._config_path = self._resolve_config_path()
        self._rebuild_rules()
        if self.tools_enabled:
            self._register_tool()
        else:
            self._remove_stale_tool()
        logger.info(
            "[输出改写器] 已加载：%d 条替换项（配置 %d / bot %d），过滤=%s，工具=%s，命令=%s",
            len(self.rules), len(self._config_rules), len(self._tool_rules),
            "开" if self.filter_enabled else "关",
            "开" if self.tools_enabled else "关",
            "开" if self.commands_enabled else "关",
        )

    async def terminate(self):
        self._unregister_tool()
        self._detach_acc()
        logger.info("[输出改写器] 已卸载")
