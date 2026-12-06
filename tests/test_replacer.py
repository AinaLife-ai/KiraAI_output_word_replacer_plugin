"""输出改写器 —— 自检套件

用法（需要 KiraAI 框架在 PYTHONPATH 里）：

    PYTHONPATH=/path/to/KiraAI:. python3 tests/test_replacer.py

核心不变量：
  1. 只有文本节点被改写（标签、属性、代码围栏不动）；
  2. 替换是单遍的（A→B、B→C 不会链式连改），替换值按纯文本转义；
  3. 过滤只认「整条/整块完全相等」，严格模式不放过大小写与标点差异；
  4. 输出永远可解析；<msg> 数与解析出的链数永远一致（message_id 不错位）；
  5. 过滤后历史里写占位符（默认 <retry/>），不会发出去；
  6. acc 抢发台账与最终文本保持同一形态（不会重复投递）。
"""

import asyncio
import html
import os
import re
import sys
import tempfile
import xml.etree.ElementTree as ET

# 框架日志会往 cwd/data 里写文件，测试时切到临时目录，避免污染仓库
os.chdir(tempfile.mkdtemp(prefix="owr_test_"))
os.makedirs(os.path.join(os.getcwd(), "data"), exist_ok=True)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import main as owr  # noqa: E402
from core.chat.message_elements import Text  # noqa: E402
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


def mk(cfg=None):
    base = {"enabled": True}
    if cfg:
        base.update(cfg)
    return owr.OutputRewriterPlugin(None, base)


def run(plugin, text, tool_calls=None):
    from core.provider import LLMResponse

    resp = LLMResponse(text_response=text, tool_calls=tool_calls or [])
    asyncio.run(plugin.rewrite_response(None, resp))
    return resp.text_response


def parseable(text):
    try:
        ET.fromstring(f"<root>{text}</root>")
        return True
    except Exception:
        return False


class TextTag(BaseTag):
    name = "text"
    description = ""
    parent = "msg"

    async def handle(self, value, **kwargs):
        return Text(value)


def tag_set():
    ts = TagSet()
    ts.register(TextTag())
    return ts


def chains_of(text):
    return asyncio.run(MessageDeliveryService.parse_xml(text.strip(), tag_set()))


def norm(text):
    """与 acc early_sent._norm_seg 同口径：去标签、反转义、去空白。"""
    text = re.sub(r"<[^>]*>", "", text or "")
    text = html.unescape(text)
    return re.sub(r"\s+", "", text)


def main():
    print("[1] 规则解析")
    p = mk({"replacements": ["星月/星师傅", "a=>b", "c→d", "x\\/y/z", "删掉/", "# 注释/忽略"]})
    check("斜杠分隔", p.rules.get("星月") == ["星师傅"])
    check("=> 分隔", p.rules.get("a") == ["b"])
    check("→ 分隔", p.rules.get("c") == ["d"])
    check("转义斜杠", p.rules.get("x/y") == ["z"])
    # 通配符字符的转义：原词/替换值两侧共用同一套
    check("\\* 转义成字面星号", owr._split_rule(r"a\*/b") == ("a*", "b"))
    check("\\_ 转义成字面下划线", owr._split_rule(r"a\_b/c") == ("a_b", "c"))
    check("\\? 转义成字面问号", owr._split_rule(r"a\?/b") == ("a?", "b"))
    check("未转义保持原样", owr._split_rule("a_b/c") == ("a_b", "c"))
    check("右侧为空=删除", p.rules.get("删掉") == [""])
    check("注释跳过", "# 注释" not in p.rules)
    p2 = mk({"replacements": ["a/1", "a/2"]})
    check("同一原词收集多个替换", p2.rules.get("a") == ["1", "2"], p2.rules)
    p3 = mk({"replacements": "星月/星师傅"})
    check("非列表配置不崩", p3.rules == {})
    p4 = mk({"replacements": ["没有分隔符"]})
    check("缺少分隔符被跳过", p4.rules == {})
    # 分隔符取最先出现的那一个：替换值里含 → 或 => 不能再把整行劈错
    check("替换值里的 → 不抢分隔符", owr._split_rule("星月/星→师傅") == ("星月", "星→师傅"))
    check("替换值里的 => 不抢分隔符", owr._split_rule("a/b=>c") == ("a", "b=>c"))
    check("箭头在斜杠前仍按箭头", owr._split_rule("a→b/c") == ("a", "b/c"))
    check("转义斜杠不参与分隔", owr._split_rule("a\\/b/c") == ("a/b", "c"))

    print("[2] 替换机制")
    p = mk({"replacements": ["星月/星师傅", "星师傅/老师"]})
    check("单遍：不链式连改", run(p, "<msg><text>星月来了</text></msg>") == "<msg><text>星师傅来了</text></msg>")
    p = mk({"replacements": ["星月/\\s"]})
    check("\\s 替换成空格", p.rules.get("星月") == [" "] and
          run(p, "<msg><text>星月来了</text></msg>") == "<msg><text> 来了</text></msg>")
    p = mk({"replacements": ["星月/"]})
    check("右侧留空＝删除", p.rules.get("星月") == [""] and
          run(p, "<msg><text>星月来了</text></msg>") == "<msg><text>来了</text></msg>")
    p = mk({"replacements": [" 我认/"]})
    check("空格是规则内容（前导）", p.rules == {" 我认": [""]}, p.rules)
    check("带空格规则能删干净", run(p, "<msg><text>你说的对 我认</text></msg>") == "<msg><text>你说的对</text></msg>")
    check("带空格规则不误伤「我认为」", run(p, "<msg><text>我认为</text></msg>") == "<msg><text>我认为</text></msg>")
    p = mk({"replacements": ["我认 /"]})
    check("空格是规则内容（尾随）", p.rules == {"我认 ": [""]}, p.rules)
    check("尾随空格规则能删干净", run(p, "<msg><text>我认 你说的对</text></msg>") == "<msg><text>你说的对</text></msg>")
    p = mk({"replacements": ["，我认/"]})
    check("标点写进规则", run(p, "<msg><text>说的对，我认</text></msg>") == "<msg><text>说的对</text></msg>")
    p = mk({"replacements": ["星月/ 星师傅"]})
    check("替换结果可带前导空格", run(p, "<msg><text>星月来了</text></msg>") == "<msg><text> 星师傅来了</text></msg>")
    p = mk({"replacements": [" 星月/ 星师傅 "]})
    check("规则两侧空白有意义", p.rules == {" 星月": [" 星师傅 "]}, p.rules)
    p = mk({"replacements": ["星月/星 师 傅"]})
    check("替换词内部空格保留", p.rules == {"星月": ["星 师 傅"]}, p.rules)
    p = mk({"replacements": ["  # 注释/忽略"]})
    check("前导空白的注释行被跳过", p.rules == {}, p.rules)
    p = mk({"replacements": [" /_"]})
    check("原词可以只有空白（把空格换成下划线）", p.rules == {" ": ["_"]} and
          run(p, "<msg><text>a b c</text></msg>") == "<msg><text>a_b_c</text></msg>")
    p = mk({"replacements": ["   /_"]})
    check("多空格原词按连续空白匹配", p.rules == {"   ": ["_"]} and
          run(p, "<msg><text>a   b</text></msg>") == "<msg><text>a_b</text></msg>")
    p = mk({"replacements": ["星月/星师傅\r\n"]})
    check("行尾换行符被去掉", p.rules == {"星月": ["星师傅"]}, p.rules)
    p = mk({"replacements": ["星师傅/老师", "星月/星师傅"]})
    check("单遍：顺序无关", run(p, "<msg><text>星月</text></msg>") == "<msg><text>星师傅</text></msg>")
    p = mk({"replacements": ["a/\\1"]})
    out = run(p, "<msg><text>a</text></msg>")
    check("模板注入不再是异常", "\\1" in out, out)
    p = mk({"replacements": ["x/<b>&"]})
    out = run(p, "<msg><text>x</text></msg>")
    check("替换值被转义", "&lt;b&gt;&amp;" in out, out)
    check("替换后仍可解析", parseable(out))
    p = mk({"replacements": ["星月/星师傅"]})
    out = run(p, '<msg><text>星月</text><img path="星月.png"/></msg>')
    check("属性不被改写", 'path="星月.png"' in out, out)
    check("文本被改写", "<text>星师傅</text>" in out)
    p = mk({"replacements": ["text/txt", "msg/message"]})
    out = run(p, "<msg><text>hello</text></msg>")
    check("标签名不被改写", out.startswith("<msg><text>"), out)
    p = mk({"replacements": ["星月/星师傅"]})
    out = run(p, "<msg><text>```\n星月\n``` 星月</text></msg>")
    check("代码围栏不替换", "```\n星月\n```" in out and "星师傅</text>" in out, out)
    p = mk({"replacements": ["AB/X", "A/Y"]})
    check("长词优先", run(p, "<msg><text>AB</text></msg>") == "<msg><text>X</text></msg>")

    p = mk({"replacements": ["星月/星师傅"]})
    check("功能标签的值不被改写", run(p, "<ignore>星月</ignore><msg><text>星月</text></msg>")
          == "<ignore>星月</ignore><msg><text>星师傅</text></msg>")
    check("reasoning 块不被改写", run(p, "<reasoning>星月</reasoning><msg><text>星月</text></msg>")
          == "<reasoning>星月</reasoning><msg><text>星师傅</text></msg>")
    check("裸文本被改写", run(p, "星月") == "星师傅")

    p = mk({"replacements": ["amp/X", "&/and"]})
    out = run(p, "<msg><text>A &amp; B</text></msg>")
    check("实体里的 amp 不被当成正文", out == "<msg><text>A and B</text></msg>", out)
    p = mk({"replacements": ["a&b/OK"]})
    check("规则可匹配反转义后的 &", run(p, "<msg><text>a&amp;b</text></msg>") == "<msg><text>OK</text></msg>")

    print("[2.5] 同一原词多替换：随机")
    p = mk({"replacements": ["星月/星师傅", "星月/星老师"]})
    seen = {run(p, "<msg><text>星月来了</text></msg>") for _ in range(60)}
    check("多个替换都会出现", len(seen) == 2, seen)
    p = mk({"replacements": ["星月/星师傅", "星月/星老师", "星月/"]})
    seen = {run(p, "<msg><text>星月来了</text></msg>") for _ in range(150)}
    check("删除也是候选之一", len(seen) == 3, seen)
    p = mk({"replacements": ["星月/星师傅", "星月/星老师"]})
    mixed = any(
        ("星师傅" in (out := run(p, "<msg><text>星月甲 星月乙</text></msg>")))
        and ("星老师" in out)
        for _ in range(60)
    )
    check("默认：同一句里可以出现多个名字", mixed)
    p = mk({"replacements": ["星月/星师傅", "星月/星老师"], "random_per_occurrence": False})
    ok = True
    for _ in range(30):
        out = run(p, "<msg><text>星月甲 星月乙</text></msg>")
        if out not in ("<msg><text>星师傅甲 星师傅乙</text></msg>",
                       "<msg><text>星老师甲 星老师乙</text></msg>"):
            ok = False
            break
    check("关掉开关后每句只用一个", ok, out)
    out = run(p, "<msg><text>星月甲</text></msg><msg><text>星月乙</text></msg>")
    check("关掉开关后整轮同一变体", out in (
        "<msg><text>星师傅甲</text></msg><msg><text>星师傅乙</text></msg>",
        "<msg><text>星老师甲</text></msg><msg><text>星老师乙</text></msg>"), out)
    p = mk({"replacements": ["a/x", "a/x"]})
    check("完全重复的替换去重", p.rules.get("a") == ["x"], p.rules)

    print("[3] 过滤匹配（严格）")
    p = mk({"filter_enabled": True})
    en = owr.DEFAULT_FILTER_PATTERNS[0]
    zh = owr.DEFAULT_FILTER_PATTERNS[1]
    gg = owr.DEFAULT_FILTER_PATTERNS[2]
    check("英文罐头命中", run(p, f"<msg><text>{en}</text></msg>") == "<retry/>")
    check("中文罐头命中", run(p, f"<msg><text>{zh}</text></msg>") == "<retry/>")
    check("Google 罐头命中", run(p, f"<msg><text>{gg}</text></msg>") == "<retry/>")
    check("大小写不同 → 严格不命中", run(p, f"<msg><text>{en.upper()}</text></msg>").startswith("<msg>"))
    check("多一个感叹号 → 不命中", run(p, f"<msg><text>{en}!</text></msg>").startswith("<msg>"))
    check("中文缺句号 → 不命中", run(p, f"<msg><text>{zh[:-1]}</text></msg>").startswith("<msg>"))
    check("正常聊天不误伤", run(p, "<msg><text>今天天气不错</text></msg>") == "<msg><text>今天天气不错</text></msg>")
    check("只命中一半不误伤", run(p, f"<msg><text>前缀 {en}</text></msg>").startswith("<msg>"))

    print("[4] 过滤匹配（宽松，需显式开启）")
    p = mk({"filter_enabled": True, "filter_match": "宽松（忽略大小写/引号/空白/链接）"})
    check("宽松：大写命中", run(p, f"<msg><text>{en.upper()}</text></msg>") == "<retry/>")
    check("宽松：多标点命中", run(p, f"<msg><text>{en}!</text></msg>") == "<retry/>")
    check("宽松：缺句号命中", run(p, f"<msg><text>{zh[:-1]}</text></msg>") == "<retry/>")
    gg_plain = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", gg)
    check("宽松：链接被抹平后命中", run(p, f"<msg><text>{gg_plain}</text></msg>") == "<retry/>")
    check("宽松：正常聊天仍不误伤", run(p, "<msg><text>今天天气不错</text></msg>") == "<msg><text>今天天气不错</text></msg>")

    print("[5] 正则模板")
    p = mk({"filter_enabled": True, "filter_patterns": ["re:The prompt could not be submitted\\..*"]})
    check("re: 整句匹配", run(p, "<msg><text>The prompt could not be submitted. anything</text></msg>") == "<retry/>")
    check("re: 不匹配他句", run(p, "<msg><text>The prompt was fine.</text></msg>") != "<retry/>")

    print("[5.2] 正则安全：灾难性回溯必须被拦住")
    # 这些写法在放行时会让 25 字符卡住数秒，必须静态拒绝
    evil = [r"(a+)+$", r"(a|a)*$", r"(a|aa)+$", r"(x|xy)*z", r"(\w+\s*)+$",
            r"(?:a|aa)+$", r"((a)+)+", r"(a+)(a+)+$"]
    for pat in evil:
        p = mk({"filter_enabled": True, "filter_patterns": ["re:" + pat]})
        check(f"危险正则被拒绝：{pat}", len(p._regexes) == 0, str(p._regexes))
    # 正常写法不能被误拒
    safe = [r"^abc$", r"a+b", r"(ab)+", r"(foo|bar)+", r"\d{3}-\d{4}",
            r"The prompt could not be submitted\..*", r"^([a-z]|[a-z][0-9])+$"]
    for pat in safe:
        p = mk({"filter_enabled": True, "filter_patterns": ["re:" + pat]})
        check(f"正常正则被保留：{pat}", len(p._regexes) == 1, str(p._regexes))
    # 真实罐头文本（110~317 字符）必须仍能整句匹配
    p = mk({"filter_enabled": True,
            "filter_patterns": ["re:The prompt could not be submitted\..*"]})
    long_text = "The prompt could not be submitted. " + "x" * 200
    check("长文本仍能正则整句匹配",
          run(p, f"<msg><text>{long_text}</text></msg>") == "<retry/>",
          run(p, f"<msg><text>{long_text}</text></msg>")[:40])

    print("[5.5] 过滤与替换的先后")
    p = mk({"filter_enabled": True, "replacements": ["回答/答复"]})
    zh = owr.DEFAULT_FILTER_PATTERNS[1]
    check("替换规则不会破坏过滤判定", run(p, f"<msg><text>{zh}</text></msg>") == "<retry/>")

    p = mk({"filter_enabled": True, "filter_patterns": ["re:" + "a" * 600]})
    check("超长正则不加载", len(p._regexes) == 0 and len(p._patterns) == 0)
    p = mk({"filter_enabled": True, "filter_patterns": ["x"] * 250})
    check("模板数量有上限", len(p._patterns) <= 200)

    print("[6] 占位符")
    p = mk({"filter_enabled": True})
    check("默认占位 = <retry/>", run(p, f"<msg><text>{en}</text></msg>") == "<retry/>")
    p = mk({"filter_enabled": True, "filter_placeholder_tag": "<my_tag/>"})
    check("自定义标签（完整尖括号写法）", run(p, f"<msg><text>{en}</text></msg>") == "<my_tag/>")
    p = mk({"filter_enabled": True, "filter_placeholder_tag": "<my_tag>"})
    check("自定义标签（也兼容不带自闭合）", run(p, f"<msg><text>{en}</text></msg>") == "<my_tag/>")
    p = mk({"filter_enabled": True, "filter_placeholder_tag": '<my_tag x="1"/>'})
    check("带属性也只取名字", run(p, f"<msg><text>{en}</text></msg>") == "<my_tag/>")
    p = mk({"filter_enabled": True, "filter_placeholder_tag": "my_tag/"})
    check("裸名字带斜杠也认", run(p, f"<msg><text>{en}</text></msg>") == "<my_tag/>")
    p = mk({"filter_enabled": True, "filter_placeholder_tag": ""})
    check("留空 = <retry/>", run(p, f"<msg><text>{en}</text></msg>") == "<retry/>")
    p = mk({"filter_enabled": True, "filter_placeholder": "<msg/> 沉默占位"})
    check("<msg/> 模式", run(p, f"<msg><text>{en}</text></msg>") == "<msg/>")
    p = mk({"filter_enabled": True, "filter_placeholder": "空内容"})
    check("空内容模式", run(p, f"<msg><text>{en}</text></msg>") == "")
    p = mk({"filter_enabled": True, "filter_placeholder_tag": "retry"})
    p._root_tags = {"retry"}
    check("主标签撞根级 → 备选 owr_retry", run(p, f"<msg><text>{en}</text></msg>") == "<owr_retry/>")
    p = mk({"filter_enabled": True, "filter_placeholder_tag": "retry",
            "filter_placeholder_fallback_tag": "my_fb"})
    p._root_tags = {"retry"}
    check("备选标签可自定义", run(p, f"<msg><text>{en}</text></msg>") == "<my_fb/>")
    p = mk({"filter_enabled": True, "filter_placeholder_tag": "retry"})
    p._root_tags = {"retry", "owr_retry"}
    check("两级都撞：默认不退回 <msg/>", run(p, f"<msg><text>{en}</text></msg>") == "<owr_retry/>")
    p = mk({"filter_enabled": True, "filter_placeholder_tag": "retry",
            "filter_placeholder_msg_fallback": True})
    p._root_tags = {"retry", "owr_retry"}
    check("两级都撞 + 开关打开 → <msg/>", run(p, f"<msg><text>{en}</text></msg>") == "<msg/>")
    p = mk({"filter_enabled": True, "filter_placeholder_tag": "retry",
            "filter_placeholder_fallback_tag": "坏 名字"})
    p._root_tags = {"retry"}
    check("非法备选名 → owr_retry", run(p, f"<msg><text>{en}</text></msg>") == "<owr_retry/>")
    p = mk({"filter_enabled": True, "filter_placeholder_tag": "bad name!"})
    check("非法名字 → retry", run(p, f"<msg><text>{en}</text></msg>") == "<retry/>")
    p = mk({"filter_enabled": True, "filter_placeholder_tag": "星"})
    check("非 ASCII 名字 → retry", run(p, f"<msg><text>{en}</text></msg>") == "<retry/>")

    print("[7] 结构 / id 对齐")
    p = mk({"filter_enabled": True})
    text = f"<msg><text>{en}</text></msg><msg><text>正常回复</text></msg>"
    out = run(p, text)
    check("部分命中：只删垃圾块", out == "<msg><text>正常回复</text></msg>", out)
    check("部分命中：仍可解析", parseable(out))
    check("部分命中：<msg> 数 == 链数", len(out.split("<msg")) - 1 == len(chains_of(out)))
    out2 = run(p, f"<msg><text>{en}</text></msg><msg><text>{zh}</text></msg>")
    check("全量命中：单占位", out2 == "<retry/>", out2)
    nt = '<ignore>none</ignore><msg><text>' + en + "</text></msg>"
    out3 = run(p, nt)
    check("根标签被保留", out3.startswith("<ignore>none</ignore>"), out3)
    check("root 标签存在时不追加占位（避免被修复器降级）", out3 == "<ignore>none</ignore>", out3)

    # 真实 add_message_ids：一条一条贴，数量对齐时 id 顺序必须正确
    out = run(p, f"<msg><text>{en}</text></msg><msg><text>甲</text></msg><msg><text>乙</text></msg>")
    actions = chains_of(out)
    results = []
    from core.chat.message_utils import KiraIMSentResult
    for i, _ in enumerate(actions):
        results.append(KiraIMSentResult(ok=True, message_id=f"id{i}"))
    raw = MessageDeliveryService.add_message_ids(out, results)
    check("id 数量对齐", raw.count("<msg") == len(actions), raw)
    check("id 顺序正确", raw.index('id0') < raw.index('id1'), raw)

    print("[8] tool_calls 中间步")
    p = mk({"replacements": ["星月/星师傅"], "filter_enabled": True})
    out = run(p, f"<msg><text>星月 {en}</text></msg>", tool_calls=[{"id": "t"}])
    check("中间步只换词不吞消息", "星师傅" in out and out.startswith("<msg>"), out)

    print("[9] 空块清理")
    p = mk({"replacements": ["全部删掉/"]})
    out = run(p, "<msg><text>全部删掉</text></msg>")
    check("替换后空块被删除（不发空气泡）", out == "", out)
    check("空块删除后解析为 0 条", len(chains_of(out)) == 0)
    p = mk({"replacements": ["不会命中/x"]})
    check("模型自己的 <msg/> 不被误删", run(p, "<msg/>") == "<msg/>")
    p = mk({"replacements": ["星月/"]})
    out = run(p, "<msg><text>星月</text><at>1</at></msg>")
    check("带其它元素的块不删", "<at>1</at>" in out, out)
    p = mk({"replacements": ["星月/"]})
    check("删空且只有 text 的块被删", run(p, "<msg><text>星月</text></msg>") == "")
    p = mk({"replacements": ["星月/星师傅"]})
    check("有替换时 <msg/> 也保留",
          run(p, "<msg/><msg><text>星月</text></msg>") == "<msg/><msg><text>星师傅</text></msg>",
          run(p, "<msg/><msg><text>星月</text></msg>"))

    print("[10] 零配置不侵入")
    p = mk()
    check("无规则+过滤关：原样返回", run(p, "<msg/>") == "<msg/>")
    p = mk({"replacements": ["不存在/x"]})
    check("有规则但未命中：原样返回", run(p, "<msg><text>abc</text></msg>") == "<msg><text>abc</text></msg>")

    p = mk({"enabled": False, "replacements": ["星月/星师傅"], "filter_enabled": True})
    check("总开关关闭时不改写", run(p, "<msg><text>星月</text></msg>") == "<msg><text>星月</text></msg>")

    print("[11] acc 台账不变量")
    p = mk({"replacements": ["星月/星师傅"], "filter_enabled": True})
    full = run(p, f"<msg><text>星月你好</text></msg><msg><text>{en}</text></msg>")
    segs = [p._transform("<msg><text>星月你好</text></msg>", use_placeholder=False),
            p._transform(f"<msg><text>{en}</text></msg>", use_placeholder=False)]
    check("被过滤的段变成空", segs[1] == "")
    check("保留段的文本能在最终文本里锚定", norm(segs[0]) and norm(segs[0]) in norm(full), f"{segs} / {full}")

    print("[12] 额外边界")
    p = mk({"filter_enabled": True})
    check("占位符不产生消息", len(chains_of("<retry/>")) == 0)
    cut = en.index(" yet ") + 5
    two = f"<msg><text>{en[:cut]}</text></msg><msg><text>{en[cut:]}</text></msg>"
    check("跨两条 msg 拼接也能命中", run(p, two) == "<retry/>", run(p, two))
    check("裸文本（没有 <msg>）也能被过滤", run(p, en) == "<retry/>", run(p, en))
    check("裸文本正常聊天不误伤", run(p, "今天天气不错") == "今天天气不错")
    # 拆成两条的罐头话术仍能识别；正常两条既不误删单块也不误删整条
    _cut = en.index(" yet ") + 5
    _two = (f"<msg><text>{en[:_cut]}</text></msg>"
            f"<msg><text>{en[_cut:]}</text></msg>")
    check("拆成两条的罐头仍命中", run(p, _two) == "<retry/>", run(p, _two))
    _mix = f"<msg><text>你好</text></msg><msg><text>{en}</text></msg>"
    check("正常+罐头只删罐头那条",
          run(p, _mix) == "<msg><text>你好</text></msg>", run(p, _mix))
    check("正常两条都不动",
          run(p, "<msg><text>今天天气</text></msg><msg><text>真不错</text></msg>")
          == "<msg><text>今天天气</text></msg><msg><text>真不错</text></msg>")
    check("root 标签 + 裸文本不误删", run(p, "<ignore>none</ignore>") == "<ignore>none</ignore>")
    p2 = mk({"enabled": True})
    import dataclasses
    from core.provider import LLMResponse
    # 3.0.x 的 LLMResponse 没有 status 字段（3.1.2+ 才有）。有就验「错误响应不处理」，
    # 没有就退回验「正常响应会被处理」，两边都算有效断言，不做 SKIP。
    if any(f.name == "status" for f in dataclasses.fields(LLMResponse)):
        resp = LLMResponse(text_response=f"<msg><text>{en}</text></msg>", status="error")
        asyncio.run(p2.rewrite_response(None, resp))
        check("status=error 不处理", resp.text_response.startswith("<msg>"))
    else:
        p2b = mk({"replacements": ["星月/星师傅"]})
        resp = LLMResponse(text_response="<msg><text>星月</text></msg>")
        asyncio.run(p2b.rewrite_response(None, resp))
        check("正常响应被改写（该版本无 status 字段）",
              resp.text_response == "<msg><text>星师傅</text></msg>", resp.text_response)
    p3 = mk({"replacements": ["星月/星师傅"]})
    resp = LLMResponse(text_response="<msg><text>星月</text></msg>", reasoning_content="星月")
    asyncio.run(p3.rewrite_response(None, resp))
    check("reasoning_content 不被改写", resp.reasoning_content == "星月")
    p4 = mk({"filter_enabled": True, "filter_placeholder": "空内容"})
    out = run(p4, '<ignore>none</ignore><msg><text>' + en + "</text></msg>")
    check("空内容模式仍保留根标签", out == "<ignore>none</ignore>", out)
    p5 = mk({"replacements": ["&/&amp;"]})
    out = run(p5, "<msg><text>&</text></msg>")
    check("替换值再次转义后仍是单层实体", out == "<msg><text>&amp;amp;</text></msg>", out)

    print("[12.5] 退化输入性能")
    import time as _time
    p = mk({"replacements": ["星月/星师傅"], "filter_enabled": True})
    pathological = "<" * 50000
    t0 = _time.perf_counter()
    out = run(p, pathological)
    dt = _time.perf_counter() - t0
    check("5 万个裸 < 不被正则拖死（<1s）", dt < 1.0, f"{dt:.3f}s")
    check("退化输入原样返回", out == pathological)

    print("[12.6] 响应对象异常形态")
    p = mk({"replacements": ["星月/星师傅"]})
    for label, val in (("None", None), ("数字", 123), ("bytes", b"abc"), ("列表", ["x"])):
        try:
            import types as _t
            r = _t.SimpleNamespace(text_response=val)
            asyncio.run(p.rewrite_response(None, r))
            check(f"text_response 是{label}时不崩", True)
        except Exception as exc:                       # noqa: BLE001
            check(f"text_response 是{label}时不崩", False, repr(exc)[:80])
    try:
        r = __import__("types").SimpleNamespace()      # 完全没有该属性
        asyncio.run(p.rewrite_response(None, r))
        check("缺 text_response 属性时不崩", True)
    except Exception as exc:                           # noqa: BLE001
        check("缺 text_response 属性时不崩", False, repr(exc)[:80])

    print("[12.7] 属性值含 > 时不能漏改")
    p = mk({"replacements": ["星月/星师傅"]})
    # 旧扫描器在引号内的 > 处截断，导致同一 <text> 后续正文全部漏改
    src = '<msg><text>前面<img path="a>b"/>星月在这里</text></msg>'
    out = p._transform(src)
    check("引号内的 > 不截断标签", "星师傅在这里" in out, out)
    check("属性值本身不被改写", 'path="a>b"' in out, out)
    check("结果仍可解析", parseable(out), out)
    src2 = "<msg><text>星月</text><img path='a>b.png'/></msg>"
    out2 = p._transform(src2)
    check("单引号属性同样安全", "星师傅" in out2 and "a>b.png" in out2, out2)

    print("[12.8] 不可见字符不应让空块留下、也不应让罐头漏判")
    p = mk({"replacements": ["我认/"]})
    check("只剩零宽字符的块被丢弃",
          p._transform("<msg><text>我认\u200b</text></msg>") == "")
    check("只剩 BOM 的块被丢弃",
          p._transform("<msg><text>我认\ufeff</text></msg>") == "")
    p = mk({"filter_enabled": True, "filter_patterns": [en]})
    check("前后零宽的罐头仍命中",
          p._transform(f"<msg><text>\u200b{en}\u200b</text></msg>") == "<retry/>")
    check("中间夹零宽的罐头仍命中",
          p._transform(f"<msg><text>{en.replace(' yet ', ' ye\u200bt ')}</text></msg>") == "<retry/>")
    check("正常内容不被误删",
          p._transform("<msg><text>\u200b你好</text></msg>") == "<msg><text>\u200b你好</text></msg>")

    print("[12.9] 内部状态不一致时不崩")
    p = mk({"replacements": ["甲/乙"]})
    p.rules = {"戊": ["己"]}          # 人为制造 rules / pattern 不同步
    p._exempt_pattern = None
    check("_pick 不抛 KeyError", p._pick("甲", __import__("random").Random(0), 0) == "甲")
    check("_replace_segment 不抛", p._replace_segment("甲", __import__("random").Random(0), 0) == "甲")

    print("[13] 幂等性")
    p = mk({"replacements": ["星月/星师傅"]})
    once = run(p, "<msg><text>星月</text></msg>")
    twice = run(p, once)
    check("二次改写不再变化", once == twice, f"{once} / {twice}")

    print()
    print("=" * 56)
    print(f"总计 {PASS + FAIL} 条断言：通过 {PASS}，失败 {FAIL}")
    print("=" * 56)
    if FAIL:
        print("失败项：", ", ".join(FAILED))
        sys.exit(1)


if __name__ == "__main__":
    main()
