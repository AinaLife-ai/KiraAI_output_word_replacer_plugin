"""运行时规则管理（工具 / 命令）自检

用法：PYTHONPATH=/path/to/KiraAI:. python3 tests/test_manage.py
"""

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

os.chdir(tempfile.mkdtemp(prefix="owr_manage_"))
os.makedirs(os.path.join(os.getcwd(), "data"), exist_ok=True)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import main as owr  # noqa: E402
from core.chat.message_elements import Text  # noqa: E402
from core.chat.message_utils import MessageChain  # noqa: E402
from core.provider import LLMResponse  # noqa: E402

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print(f"  ✗ {name}  {detail}")


class FakeToolMgr:
    def __init__(self):
        self.tools = {}

    def register_tool(self, name, description, parameters, func):
        self.tools[name] = func

    def unregister_tool(self, name):
        self.tools.pop(name, None)


class FakeProcessor:
    def __init__(self):
        self.sent = []

    async def send_message_chain(self, session, chain, **kwargs):
        self.sent.append("".join(e.text for e in chain if isinstance(e, Text)))
        return None


class FakeClient:
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    async def send_action(self, action, params, **kwargs):
        self.calls.append((action, params))
        if self.fail:
            raise RuntimeError("send failed")
        return {"status": "ok"}


class FakeAdapter:
    def __init__(self, client):
        self.client = client
        self.name = "qq"
        self.platform = "QQ"

    def get_client(self):
        return self.client


class FakeAdapterMgr:
    def __init__(self, adapter):
        self.adapter = adapter

    def get_adapter(self, name):
        return self.adapter


class FakePluginMgr:
    def __init__(self):
        self.plugin_configs = {}


class FakeCtx:
    def __init__(self, data_dir, client=None):
        self._dir = Path(data_dir)
        self.tool_mgr = FakeToolMgr()
        self.message_processor = FakeProcessor()
        self.adapter_mgr = FakeAdapterMgr(FakeAdapter(client or FakeClient()))
        self.plugin_mgr = FakePluginMgr()

    def get_plugin_data_dir(self):
        return self._dir


class Sender:
    def __init__(self, uid):
        self.user_id = str(uid)


class Msg:
    def __init__(self, uid):
        self.sender = Sender(uid)
        self.is_notice = False


class Batch:
    def __init__(self, *uids):
        self.messages = [Msg(u) for u in uids]
        self.adapter = SimpleNamespace(name="qq", platform="QQ")
        self.session = SimpleNamespace(session_type="gm", session_id="123", sid="qq:gm:123")
        self.self_id = "999"
        self.bot = SimpleNamespace(nickname="bot")


class SingleEvent:
    def __init__(self, uid, text, sid="qq:gm:123"):
        self.message = SimpleNamespace(chain=MessageChain([Text(text)]), sender=Sender(uid))
        self.session = SimpleNamespace(sid=sid, session_type="gm", session_id="123")
        self.adapter = SimpleNamespace(name="qq", platform="QQ")
        self.self_id = "999"
        self.bot = SimpleNamespace(nickname="bot")
        self.is_notice = False
        self.discarded = False
        self.stopped = False

    def discard(self, force=False):
        self.discarded = True

    def stop(self):
        self.stopped = True


def mk(ctx=None, **overrides):
    cfg = {"enabled": True, "replacements": ["原词/候选"]}
    cfg.update(overrides)
    return owr.OutputRewriterPlugin(ctx, cfg)


def run(p, text):
    resp = LLMResponse(text_response=text)
    asyncio.run(p.rewrite_response(None, resp))
    return resp.text_response


def call(p, event, **kwargs):
    return asyncio.run(p._tool_manage(event, **kwargs))


def main():
    print("[1] 工具：开关 / 白名单 / 增删改查")
    p = mk()
    check("默认关闭", call(p, Batch("1"), action="list") == "替换项管理工具未启用。")
    check("无会话上下文直接拒绝", asyncio.run(p._tool_manage(None, action="list")).startswith("缺少会话上下文"))
    p = mk(tools_enabled=True)
    check("白名单为空 = 不限制", "原词 → 候选" in call(p, Batch("1"), action="list"))
    p = mk(tools_enabled=True, tool_allowed_users=["42"])
    check("白名单不命中 → 拒绝", "没有白名单用户" in call(p, Batch("1"), action="list"))
    check("白名单命中 → 放行", "原词 → 候选" in call(p, Batch("1", "42"), action="list"))

    p = mk(tools_enabled=True)
    out = call(p, Batch("1"), action="add", items=[{"old": "甲", "replacement": "乙"},
                                                   {"old": "丙", "replacement": "丁"}])
    check("批量新增", "已新增 2 项" in out and p.rules.get("甲") == ["乙"], out)
    check("重复新增不重复", "1 项已存在" in call(p, Batch("1"), action="add",
                                                items=[{"old": "甲", "replacement": "乙"}]))
    out = call(p, Batch("1"), action="add", items=[{"old": "甲", "replacement": ""}])
    check("空候选 = 删词项", out.startswith("已新增") and "" in p.rules["甲"], out)
    out = call(p, Batch("1"), action="update",
               items=[{"old": "甲", "replacement": "乙", "new_replacement": "戊"}])
    check("单项修改", "已修改 1 项" in out and p.rules.get("甲") == ["", "戊"], out)
    out = call(p, Batch("1"), action="update",
               items=[{"old": "甲", "replacement": "", "new_replacement": "戊"}])
    check("目标已存在 → 合并", "合并" in out and p.rules.get("甲") == ["戊"], out)
    out = call(p, Batch("1"), action="delete", items=[{"old": "甲", "replacement": "戊"}])
    check("单项删除", "已删除 1 项" in out and "甲" not in p.rules, out)
    out = call(p, Batch("1"), action="delete", items=[{"old": "甲", "replacement": "不存在"}])
    check("未找到", "未找到" in out, out)

    from core.agent.func_tool_manager import _LegacyFuncTool
    p = mk(tools_enabled=True)
    tool = _LegacyFuncTool(name=owr.TOOL_NAME, description=owr.TOOL_DESC,
                           parameters=owr.TOOL_PARAMS, func=p._tool_manage)
    check("工具包装调用正常", "替换规则" in asyncio.run(tool.execute(Batch("1"), action="list")))
    check("无事件调用不崩", asyncio.run(tool.execute(action="list")).startswith("缺少会话上下文"))

    ctx0 = FakeCtx(tempfile.mkdtemp())
    ctx0.tool_mgr.tools[owr.TOOL_NAME] = lambda: None
    p0 = mk(ctx0, tools_enabled=False)
    asyncio.run(p0.initialize())
    check("关闭时清理残留工具", owr.TOOL_NAME not in ctx0.tool_mgr.tools)
    asyncio.run(p0.terminate())

    print("[2] 权限分层")
    p = mk(tools_enabled=True, whitelist_natural_full=False, replacements=["配置/候选"])
    out = call(p, Batch("1"), action="delete", items=[{"old": "配置", "replacement": "候选"}])
    check("关掉自然语言全量后配置项不能删", "无权限" in out and p.rules.get("配置") == ["候选"], out)
    out = call(p, Batch("1"), action="update",
               items=[{"old": "配置", "replacement": "候选", "new_replacement": "新"}])
    check("关掉自然语言全量后配置项不能改", "无权限" in out, out)

    p = mk(tools_enabled=True, replacements=["配置/候选"])
    out = call(p, Batch("1"), action="delete", items=[{"old": "配置", "replacement": "候选"}])
    check("空白名单 + 自然语言全量 = 可删配置", "已删除 1 项" in out, out)

    p = mk(tools_enabled=True, bot_can_edit_all=True, replacements=["配置/候选"])
    out = call(p, Batch("1"), action="update",
               items=[{"old": "配置", "replacement": "候选", "new_replacement": "新"}])
    check("全量开关可改配置", "已修改 1 项" in out and p.rules.get("配置") == ["新"], out)

    p = mk(tools_enabled=True, tool_allowed_users=["42"], replacements=["配置/候选"])
    out = call(p, Batch("42"), action="delete", items=[{"old": "配置", "replacement": "候选"}])
    check("白名单在场可全量（默认开）", "已删除 1 项" in out and "配置" not in p.rules, out)

    p = mk(tools_enabled=True, tool_allowed_users=["42"], whitelist_natural_full=False,
           replacements=["配置/候选"])
    out = call(p, Batch("42"), action="delete", items=[{"old": "配置", "replacement": "候选"}])
    check("关掉自然语言全量后不能删配置", "无权限" in out, out)

    print("[3] 合并 / 列表")
    p = mk(tools_enabled=True, replacements=["甲/乙"], tool_rules=["甲/丙"])
    check("同原词候选合并", p.rules.get("甲") == ["乙", "丙"], p.rules)
    listing = call(p, Batch("1"), action="list")
    check("来源标注", "配置" in listing and "bot" in listing, listing)
    check("搜索命中", "甲" in call(p, Batch("1"), action="list", query="甲"))
    check("搜索不命中", "没有匹配" in call(p, Batch("1"), action="list", query="无此词"))

    print("[3.5] 无发送者的命令")
    ctxx = FakeCtx(tempfile.mkdtemp())
    p = mk(ctxx, commands_enabled=True, forward_list=False)
    ev = SingleEvent("42", "/rep list")
    ev.message.sender = None
    asyncio.run(p.handle_command(ev))
    check("无发送者不处理", not ctxx.message_processor.sent)

    print("[4] 命令")
    ctx = FakeCtx(tempfile.mkdtemp())
    p = mk(ctx, commands_enabled=True, command_allowed_users=["42"], forward_list=False)
    ev = SingleEvent("7", "/rep add 甲/乙")
    asyncio.run(p.handle_command(ev))
    check("非白名单被拒绝", "没有权限" in ctx.message_processor.sent[-1])
    check("命令被 discard/stop", ev.discarded and ev.stopped)

    ev = SingleEvent("42", "/rep add 甲/乙")
    asyncio.run(p.handle_command(ev))
    check("命令添加写 replacements", p._config_rules.get("甲") == ["乙"], p._config_rules)
    check("命令回复", "已添加" in ctx.message_processor.sent[-1])

    ev = SingleEvent("42", "/rep del 甲")
    asyncio.run(p.handle_command(ev))
    check("del 缺候选提示", "请指定候选" in ctx.message_processor.sent[-1])

    ev = SingleEvent("42", "/rep del 甲/乙")
    asyncio.run(p.handle_command(ev))
    check("del 单项", "已删除" in ctx.message_processor.sent[-1] and "甲" not in p.rules)

    print("[4.5] 防误伤：工具与命令")
    ctx_e = FakeCtx(tempfile.mkdtemp())
    pe = mk(ctx_e, tools_enabled=True, commands_enabled=True,
            command_allowed_users=["42"], forward_list=False,
            replacements=["我认/"], exemptions=["我认/我认*"])
    ev = SingleEvent("42", "/rep ex 我认/我认可")
    asyncio.run(pe.handle_command(ev))
    check("ex 新增成功", "已添加防误伤" in ctx_e.message_processor.sent[-1])
    check("ex 写 exemptions", any(e[2] == "我认可" for e in pe._config_exempts.get("我认", [])),
          pe._config_exempts)
    ev = SingleEvent("42", "/rep ex 我认/我*认")
    asyncio.run(pe.handle_command(ev))
    check("ex 拒绝非法形状", "不是合法形状" in ctx_e.message_processor.sent[-1])
    ev = SingleEvent("42", "/rep ex 我认/我认\\s")
    asyncio.run(pe.handle_command(ev))
    _stored = [e[3] for e in pe._config_exempts.get("我认", [])]
    check("命令保留 \\s 原文（不被反转义成空格）",
          any(x.endswith("\\s") for x in _stored), str(_stored))
    ev = SingleEvent("42", "/rep unex 我认/我认\\s")
    asyncio.run(pe.handle_command(ev))
    check("unex 能删掉同一条",
          not any(x.endswith("\\s") for x in
                  [e[3] for e in pe._config_exempts.get("我认", [])]),
          str([e[3] for e in pe._config_exempts.get("我认", [])]))

    ev = SingleEvent("42", "/rep ex")
    asyncio.run(pe.handle_command(ev))
    check("ex 无参列出", "防误伤（共" in ctx_e.message_processor.sent[-1])
    ev = SingleEvent("42", "/rep unex 我认/我认可")
    asyncio.run(pe.handle_command(ev))
    check("unex 删除成功", "已删除防误伤" in ctx_e.message_processor.sent[-1])
    ev = SingleEvent("42", "/rep unex 我认/我认可")
    asyncio.run(pe.handle_command(ev))
    check("unex 未找到提示", "没有找到" in ctx_e.message_processor.sent[-1])

    batch = Batch("42")
    out = asyncio.run(pe._tool_manage(batch, action="add", target="exempt",
                                     items=[{"old": "我认", "replacement": "*我认"}]))
    check("工具 target=exempt 新增", "已新增 1 项防误伤" in out, out)
    out = asyncio.run(pe._tool_manage(batch, action="list", target="exempt"))
    check("工具列出防误伤", "防误伤（共" in out and "*我认" in out, out)
    out = asyncio.run(pe._tool_manage(batch, action="delete", target="exempt",
                                     items=[{"old": "我认", "replacement": "*我认"}]))
    check("工具删除防误伤", "已删除 1 项防误伤" in out, out)
    out = asyncio.run(pe._tool_manage(batch, action="add", target="exempt",
                                     items=[{"old": "我认", "replacement": "我*认"}]))
    check("工具拒绝非法形状", "1 项无效" in out, out)
    out = asyncio.run(pe._tool_manage(batch, action="bogus", target="exempt"))
    check("非法 action", "action 必须是" in out, out)
    out = asyncio.run(pe._tool_manage(batch, action="list", target="bogus"))
    check("非法 target", "target 必须是" in out, out)

    pe._tool_exempts.setdefault("我认", []).append(([], [], "我认/我认"))
    pe._rebuild_exempts()
    ev = SingleEvent("42", "/rep reset confirm")
    asyncio.run(pe.handle_command(ev))
    check("reset 同时清 tool_exemptions", not pe._tool_exempts, pe._tool_exempts)
    check("reset 不动 exemptions", bool(pe._config_exempts), pe._config_exempts)

    ev = SingleEvent("42", "/rep help")
    asyncio.run(p.handle_command(ev))
    check("帮助保留彩蛋", "星月/星师傅" in ctx.message_processor.sent[-1])

    ev = SingleEvent("42", "/仇恨之书 list")
    asyncio.run(p.handle_command(ev))
    check("第二前缀生效", ev.discarded and ("共 " in ctx.message_processor.sent[-1]))

    ev = SingleEvent("42", "/rep reset")
    asyncio.run(p.handle_command(ev))
    check("reset 需确认", "confirm" in ctx.message_processor.sent[-1])

    p._tool_rules["甲"] = ["丙"]
    p._rebuild_rules()
    ev = SingleEvent("42", "/rep reset confirm")
    asyncio.run(p.handle_command(ev))
    check("reset 只清 tool_rules", "甲" not in p._tool_rules, p._tool_rules)

    ev = SingleEvent("42", "reputation")
    asyncio.run(p.handle_command(ev))
    check("前缀粘连不触发", not ev.discarded)

    p2 = mk(ctx, commands_enabled=True, command_prefixes=["rep"], forward_list=False)
    ev = SingleEvent("42", "rep list")
    asyncio.run(p2.handle_command(ev))
    check("无斜杠前缀生效", ev.discarded)
    ev = SingleEvent("42", "reputation")
    asyncio.run(p2.handle_command(ev))
    check("无斜杠前缀粘连不触发", not ev.discarded)

    print("[5] 配置写回 / 持久化")
    cfg_path = Path(tempfile.mkdtemp()) / "plugin.json"
    ctx2 = FakeCtx(tempfile.mkdtemp())
    p = mk(ctx2, tools_enabled=True)
    p._config_path = cfg_path
    call(p, Batch("1"), action="add", items=[{"old": "甲", "replacement": "乙"}])
    data = json.loads(cfg_path.read_text(encoding="utf-8"))
    check("写回 tool_rules", data.get("tool_rules") == ["甲/乙"], data.get("tool_rules"))
    check("同步内存配置", ctx2.plugin_mgr.plugin_configs.get(owr.PLUGIN_ID, {}).get("tool_rules") == ["甲/乙"])
    p2 = mk(None, tools_enabled=True)
    p2._config_rules = p._config_rules
    p2._tool_rules = p._tool_rules
    p2._rebuild_rules()
    check("重建后规则一致", p2.rules == p.rules, p2.rules)

    print("[5.5] 注释保留 / 必填校验")
    p = mk(None, tools_enabled=True, replacements=["# 这是注释", "甲/乙"])
    p._config_path = Path(tempfile.mkdtemp()) / "cfg.json"
    call(p, Batch("1"), action="add", items=[{"old": "丙", "replacement": "丁"}])
    data = json.loads(p._config_path.read_text(encoding="utf-8"))
    check("注释保留", "# 这是注释" in data.get("replacements", []), data.get("replacements"))
    out = call(p, Batch("1"), action="add", items=[{"old": "戊"}])
    check("缺少 replacement 视为无效", "1 项无效" in out, out)

    print("[6] 合并转发")
    client = FakeClient()
    ctx3 = FakeCtx(tempfile.mkdtemp(), client=client)
    p = mk(ctx3, commands_enabled=True, forward_list=True, forward_threshold=0)
    ev = Batch("1")
    asyncio.run(p._send_list(ev, "qq:gm:123", "标题\n条目一\n条目二"))
    check("调用合并转发", client.calls and client.calls[-1][0] == "send_group_forward_msg", client.calls)
    check("节点数量", len(client.calls[-1][1]["messages"]) == 3 if client.calls else False)
    check("转发成功不再发文本", not ctx3.message_processor.sent)

    client2 = FakeClient(fail=True)
    ctx4 = FakeCtx(tempfile.mkdtemp(), client=client2)
    p = mk(ctx4, commands_enabled=True, forward_list=True)
    ev = Batch("1")
    asyncio.run(p._send_list(ev, "qq:gm:123", "标题\n条目"))
    check("失败回退文本", bool(ctx4.message_processor.sent), ctx4.message_processor.sent)

    client3 = FakeClient()
    client3.send_action = lambda action, params, **kw: {"retcode": 100}
    ctx5 = FakeCtx(tempfile.mkdtemp(), client=client3)
    p = mk(ctx5, commands_enabled=True, forward_list=True, forward_threshold=0)
    asyncio.run(p._send_list(Batch("1"), "qq:gm:123", "标题\n条目"))
    check("retcode 非 0 回退文本", bool(ctx5.message_processor.sent))

    print("[7] 模型可见文案不含彩蛋")
    check("工具描述无星月", "星月" not in owr.TOOL_DESC)
    check("工具参数无星月", "星月" not in json.dumps(owr.TOOL_PARAMS, ensure_ascii=False))
    others = {k: v for k, v in owr.DEFAULT_MESSAGES.items() if k != "msg_help"}
    check("默认回复无星月", all("星月" not in v for v in others.values()))

    print()
    print(f"总计 {PASS + FAIL} 条断言：通过 {PASS}，失败 {FAIL}")
    if FAIL:
        sys.exit(1)


if __name__ == "__main__":
    main()
