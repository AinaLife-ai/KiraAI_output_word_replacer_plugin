"""实机全链路：模型输出 → 我们改写 → 框架 parse_xml → 真实 MessageChain

用法：PYTHONPATH=/var/minis/shared/kira342:. python3 tests/test_e2e_send.py

这条测试补上前面几轮的空白：不只看 resp.text_response 的字符串，
而是真的走一遍框架的 XML 解析，确认最终能构造出正确的消息链。
"""

import asyncio
import os
import sys
import tempfile

os.chdir(tempfile.mkdtemp(prefix="owr_e2e_"))
os.makedirs(os.path.join(os.getcwd(), "data"), exist_ok=True)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import main as owr  # noqa: E402
from core.chat.message_elements import Text  # noqa: E402
from core.provider import LLMResponse  # noqa: E402
from core.tag import BaseTag, TagSet  # noqa: E402
from core.workflow.src.im.message_delivery import MessageDeliveryService  # noqa: E402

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


def build_tag_set():
    """最小标签集：text / emoji / at，够覆盖常见回复形态。"""
    class TextTag(BaseTag):
        name = "text"
        description = "text"

        async def handle(self, value, **kwargs):
            return [Text(value)] if value else []

    class EmojiTag(BaseTag):
        name = "emoji"
        description = "emoji"

        async def handle(self, value, **kwargs):
            return []

    class AtTag(BaseTag):
        name = "at"
        description = "at"

        async def handle(self, value, **kwargs):
            return []

    ts = TagSet()
    for cls in (TextTag, EmojiTag, AtTag):
        ts.register(cls())
    return ts


def mk(cfg=None):
    base = {"enabled": True}
    if cfg:
        base.update(cfg)
    return owr.OutputRewriterPlugin(None, base)


async def pipeline(plugin, raw, tag_set):
    """模型输出 → 改写 → 解析，返回 (改写后文本, 消息链列表)。"""
    resp = LLMResponse(text_response=raw)
    await plugin.rewrite_response(None, resp)
    text = resp.text_response
    actions = await MessageDeliveryService.parse_xml(text, tag_set)
    chains = [a for a in actions if not hasattr(a, "tag")]
    return text, chains


def texts(chains):
    return ["".join(e.text for e in c.message_list if isinstance(e, Text)) for c in chains]


def main():
    tag_set = build_tag_set()

    print("[1] 普通改写进链路")
    p = mk({"replacements": ["星月/星师傅"]})
    _, chains = asyncio.run(pipeline(p, "<msg><text>星月你好</text></msg>", tag_set))
    check("解析出 1 条消息", len(chains) == 1, str(len(chains)))
    check("内容已替换", texts(chains) == ["星师傅你好"], str(texts(chains)))

    print("[2] 删除整块后消息数同步减少")
    p = mk({"replacements": ["我认/"]})
    _, chains = asyncio.run(pipeline(
        p, "<msg><text>第一句</text></msg><msg><text>我认</text></msg>"
           "<msg><text>第三句</text></msg>", tag_set))
    check("剩 2 条", len(chains) == 2, str(len(chains)))
    check("内容正确", texts(chains) == ["第一句", "第三句"], str(texts(chains)))

    print("[3] 豁免生效")
    p = mk({"replacements": ["我认/"], "exemptions": ["我认/我认*"]})
    _, chains = asyncio.run(pipeline(
        p, "<msg><text>我认为可以</text></msg><msg><text>好，我认</text></msg>", tag_set))
    check("豁免的那条保留", "我认为可以" in texts(chains), str(texts(chains)))
    check("短的那条被删空", "好，我认" not in "".join(texts(chains)), str(texts(chains)))

    print("[4] 清理残留")
    p = mk({"replacements": ["我认/"], "eat_adjacent_on_delete": "空白＋相邻标点"})
    _, chains = asyncio.run(pipeline(p, "<msg><text>说的对，我认。</text></msg>", tag_set))
    check("变成「说的对」", texts(chains) == ["说的对"], str(texts(chains)))

    print("[5] 罐头过滤 → 解析出 0 条（不发）")
    canned = ("Sorry, I haven't learned how to answer this question yet "
              "and cannot provide relevant information at this time.")
    p = mk({"filter_enabled": True, "filter_patterns": [canned]})
    text, chains = asyncio.run(pipeline(p, f"<msg><text>{canned}</text></msg>", tag_set))
    check("没有消息链", chains == [], str(texts(chains)))
    check("历史里留下占位", text == "<retry/>", text)

    print("[6] 多消息 + emoji 标签混排")
    p = mk({"replacements": ["星月/星师傅"]})
    _, chains = asyncio.run(pipeline(
        p, '<msg><text>星月</text><emoji>1</emoji></msg><msg><text>第二句</text></msg>', tag_set))
    check("两条消息", len(chains) == 2, str(len(chains)))
    check("第一条文本已改", texts(chains)[0] == "星师傅", str(texts(chains)))

    print("[7] 输出永远可解析（随机组合压测）")
    import random
    bad = 0
    for i in range(300):
        r = random.Random(i)
        pl = mk({
            "replacements": ["星月/星师傅", "我认/", "星月/星老师"],
            "exemptions": ["星月/星月儿"],
            "word_boundary_guard": r.random() < 0.5,
            "eat_adjacent_on_delete": r.choice(["不吃", "只吃空白", "空白＋相邻标点"]),
            "random_per_occurrence": r.random() < 0.5,
        })
        segs = "".join(
            f"<msg><text>{r.choice(['星月', '我认', '星月儿在这', '普通一句', '说的对，我认。'])}</text></msg>"
            for _ in range(r.randint(1, 4)))
        try:
            _, chains = asyncio.run(pipeline(pl, segs, tag_set))
            if not isinstance(chains, list):
                bad += 1
        except Exception as exc:                       # noqa: BLE001
            bad += 1
            if bad <= 3:
                print(f"    #{i} 失败: {exc!r}")
    check("300 例全部可解析", bad == 0, f"失败 {bad}")

    print()
    print("=" * 56)
    print(f"总计 {PASS + FAIL} 条断言：通过 {PASS}，失败 {FAIL}")
    print("=" * 56)
    if FAIL:
        print("失败项：", ", ".join(FAILED))
        sys.exit(1)


if __name__ == "__main__":
    main()
