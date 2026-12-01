"""输出改写器 —— 生命周期 / 热重载 / acc 协同自检

用法（需要 KiraAI 框架在 PYTHONPATH 里）：

    PYTHONPATH=/path/to/KiraAI:. python3 tests/test_lifecycle.py

覆盖三件容易出残留的事：
  1. 热重载后 registry 里的钩子不重复（框架 3.4.0 本身不清 comp.hooks）；
  2. acc 引擎包装可逆、可重挂、不会层层套娃；
  3. 同一个响应被重复处理时是幂等的（不会二次替换/二次过滤）。
"""

import asyncio
import os
import sys
import tempfile

os.chdir(tempfile.mkdtemp(prefix="owr_life_"))
os.makedirs(os.path.join(os.getcwd(), "data"), exist_ok=True)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import main as owr  # noqa: E402
from core.plugin import registry  # noqa: E402
from core.plugin.handlers import EventHandler, EventType, event_handler_reg  # noqa: E402
from core.provider import LLMResponse  # noqa: E402

PASS = 0
FAIL = 0
FAILED = []


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        FAILED.append(name)
        print(f"  ✗ {name}" + (f"  {detail}" if detail else ""))


class FakeEngine:
    def __init__(self):
        self.sent = []

    async def emit(self, seg):
        self.sent.append(seg)
        return True


class FakeAcc:
    """只保留真实 acc 里我们会碰到的两个属性：_make_engine / 引擎对象。

    _make_engine 用实例属性上的普通函数（不是绑定方法），这样身份比较稳定，
    也能验证"包装 → 还原"确实是同一个对象。
    """

    def __init__(self):
        self.engines = []
        self._orig = lambda request=None: self._new_engine()  # noqa: E731
        self._make_engine = self._orig

    def _new_engine(self):
        engine = FakeEngine()
        self.engines.append(engine)
        return engine


class FakeCtx:
    def __init__(self, acc):
        self.acc = acc

    def get_plugin_inst(self, plugin_id):
        return self.acc if plugin_id == "kira_accelerator" else None


def plugin(ctx=None, **overrides):
    cfg = {"enabled": True, "replacements": ["星月/星师傅"], "filter_enabled": True}
    cfg.update(overrides)
    return owr.OutputRewriterPlugin(ctx, cfg)


def run(p, text):
    resp = LLMResponse(text_response=text)
    asyncio.run(p.rewrite_response(None, resp))
    return resp.text_response


def main():
    print("[1] 热重载钩子去重")
    comp = registry._ensure_components("output_word_replacer")
    saved = list(comp.hooks)
    saved_reg = list(event_handler_reg.get_handlers(EventType.ON_LLM_RESPONSE))

    def stale():
        pass

    stale.__module__ = owr.__name__
    foreign = EventHandler(EventType.ON_LLM_RESPONSE, 50, lambda *_: None)
    foreign.handler.__module__ = "someone_else"

    stale1 = EventHandler(EventType.ON_LLM_RESPONSE, 60, stale)
    stale2 = EventHandler(EventType.ON_LLM_RESPONSE, 60, stale)
    comp.hooks[:] = [stale1, foreign, stale2]
    event_handler_reg.get_handlers(EventType.ON_LLM_RESPONSE).append(stale1)
    owr._drop_stale_hooks()
    check("本模块的旧钩子全部清掉", comp.hooks == [foreign], comp.hooks)
    check("别的插件钩子保留", foreign in comp.hooks)
    check("事件表里的旧钩子也被摘掉",
          stale1 not in event_handler_reg.get_handlers(EventType.ON_LLM_RESPONSE))

    comp.hooks[:] = saved
    event_handler_reg.get_handlers(EventType.ON_LLM_RESPONSE)[:] = saved_reg

    print("[2] acc 包装可逆")
    acc = FakeAcc()
    original = acc._make_engine
    p = plugin(FakeCtx(acc))
    p._try_attach_acc()
    check("已挂上包装", acc._make_engine is not original)
    engine = acc._make_engine()
    asyncio.run(engine.emit("<msg><text>星月你好</text></msg>"))
    check("抢发段被替换", engine.sent and "星师傅" in engine.sent[-1], engine.sent)
    ok = asyncio.run(engine.emit(
        "<msg><text>" + owr.DEFAULT_FILTER_PATTERNS[0] + "</text></msg>"))
    check("被过滤的段不投递", ok is True and len(engine.sent) == 1, engine.sent)
    asyncio.run(p.terminate())
    check("terminate 后还原引擎工厂", acc._make_engine is original, acc._make_engine)

    print("[3] 重载后重新挂载不套娃")
    p2 = plugin(FakeCtx(acc))
    p2._try_attach_acc()
    check("新实例重新挂上", acc._make_engine is not original)
    check("包装链指向原始工厂", getattr(acc._make_engine, "_owr_original", None) is original)
    check("不是套娃（只有一层包装）", not getattr(original, "_owr_owner", None))
    engine2 = acc._make_engine()
    asyncio.run(engine2.emit("<msg><text>星月</text></msg>"))
    check("新实例生效", engine2.sent == ["<msg><text>星师傅</text></msg>"], engine2.sent)
    p2._try_attach_acc()
    check("重复挂载不叠加", getattr(acc._make_engine, "_owr_original", None) is original)
    asyncio.run(p2.terminate())
    check("卸载干净", acc._make_engine is original)

    print("[3.5] 被别的插件包在外层时的热重载")
    acc3 = FakeAcc()
    factory = acc3._make_engine
    p3a = plugin(FakeCtx(acc3), replacements=["星月/旧称呼"])
    p3a._try_attach_acc()
    ours = acc3._make_engine

    # 模拟 xml_修复器：再包一层，并把我们记成它的 original
    def foreign_wrapper(request=None):
        return ours(request)

    foreign_wrapper._xtf_acc_original = ours
    acc3._make_engine = foreign_wrapper

    asyncio.run(p3a.terminate())
    stale = acc3._make_engine()
    asyncio.run(stale.emit("<msg><text>星月</text></msg>"))
    check("terminate 后旧层退化为直通（不套旧规则）",
          stale.sent == ["<msg><text>星月</text></msg>"], stale.sent)

    p3b = plugin(FakeCtx(acc3), replacements=["星月/新称呼"])
    p3b._try_attach_acc()
    engine3 = acc3._make_engine()
    asyncio.run(engine3.emit("<msg><text>星月</text></msg>"))
    check("重挂后只执行当前规则", engine3.sent == ["<msg><text>新称呼</text></msg>"], engine3.sent)
    asyncio.run(p3b.terminate())
    check("最终还原到原始工厂", acc3._make_engine is not None
          and getattr(acc3._make_engine, "_xtf_acc_original", None) is factory)

    print("[3.6] 多替换随机 + acc 一致性")
    acc4 = FakeAcc()
    p4 = plugin(FakeCtx(acc4), replacements=["星月/星师傅", "星月/星老师"])
    p4._try_attach_acc()
    eng4 = acc4._make_engine()
    asyncio.run(eng4.emit("<msg><text>星月甲</text></msg>"))
    asyncio.run(eng4.emit("<msg><text>星月乙</text></msg>"))
    sent = list(eng4.sent)
    check("两个抢发段都完成了替换", len(sent) == 2 and all("星" in s for s in sent), sent)

    resp = LLMResponse(text_response="<msg><text>星月甲</text></msg><msg><text>星月乙</text></msg>")
    resp.__dict__["_accel_early_sent_segments"] = [
        "<msg><text>星月甲</text></msg>", "<msg><text>星月乙</text></msg>"]
    eng4.on_complete(resp)
    asyncio.run(p4.rewrite_response(None, resp))
    ledger = resp.__dict__.get("_accel_early_sent_segments", [])
    check("台账与已发段完全一致", ledger == sent, f"{ledger} / {sent}")
    check("最终正文包含两个已发段",
          sent[0] in resp.text_response and sent[1] in resp.text_response, resp.text_response)

    print("[4] 幂等 / 重复处理")
    p3 = plugin()
    text = "<msg><text>星月来了</text></msg>"
    once = run(p3, text)
    twice = run(p3, once)
    check("重复处理不再变化", once == twice, f"{once} / {twice}")
    p4 = plugin()
    canned = "<msg><text>" + owr.DEFAULT_FILTER_PATTERNS[1] + "</text></msg>"
    first = run(p4, canned)
    second = run(p4, first)
    check("重复过滤仍是同一个占位", first == second == "<retry/>", f"{first} / {second}")

    print("[5] 无规则/关闭时不碰内容")
    p5 = plugin(replacements=[], filter_enabled=False)
    check("零配置原样返回", run(p5, "<msg/>") == "<msg/>")
    p6 = plugin(enabled=False)
    acc2 = FakeAcc()
    p6.ctx = FakeCtx(acc2)
    p6._try_attach_acc()
    check("关闭时不挂 acc", acc2._make_engine is acc2._orig)

    print()
    print("=" * 56)
    print(f"总计 {PASS + FAIL} 条断言：通过 {PASS}，失败 {FAIL}")
    print("=" * 56)
    if FAIL:
        print("失败项：", ", ".join(FAILED))
        sys.exit(1)


if __name__ == "__main__":
    main()
