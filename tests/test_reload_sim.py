"""热重载残留模拟（可独立运行）

用法：PYTHONPATH=/path/to/KiraAI:. python3 tests/test_reload_sim.py

模拟 KiraAI 插件的三条真实路径：
  1. 首次加载；
  2. WebUI 改配置 → init_plugin（terminate + 新实例，不重新导入模块）；
  3. 从磁盘重载 → prepare_plugin_reload（terminate + 清模块 + 重新导入）。

断言每次都只有 1 个 llm_request + 1 个 llm_response 钩子，
`registry._plugin_components` 里的钩子数也不膨胀（框架 3.4.0 本身不清这里，
插件在导入时做了去重护栏）。
"""

import os
import sys
import tempfile

os.chdir(tempfile.mkdtemp(prefix="owr_reload_"))
os.makedirs(os.path.join(os.getcwd(), "data"), exist_ok=True)

FRAMEWORK = os.environ.get("KIRA_FRAMEWORK", "")
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if FRAMEWORK and os.path.isdir(FRAMEWORK):
    sys.path.insert(0, FRAMEWORK)
sys.path.insert(0, REPO)

from core.plugin import registry  # noqa: E402
from core.plugin.handlers import EventType, event_handler_reg  # noqa: E402
from core.plugin.manager import PluginManager  # noqa: E402

PID = "output_word_replacer"
PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✓ {name}")
    else:
        FAIL += 1
        print(f"  ✗ {name}  {detail}")


def counts():
    comp = registry._plugin_components.get(PID)
    return (
        len(comp.hooks) if comp else 0,
        len(event_handler_reg.get_handlers(EventType.ON_LLM_RESPONSE)),
        len(event_handler_reg.get_handlers(EventType.ON_LLM_REQUEST)),
    )


def main():
    pm = PluginManager.__new__(PluginManager)
    pm.plugin_instances = {}
    pm.ctx = None

    def cycle(tag, expect=(2, 1, 1)):
        import main as plugin_main
        inst = plugin_main.OutputRewriterPlugin(
            None, {"enabled": True, "replacements": ["星月/星师傅"], "filter_enabled": True})
        pm.plugin_instances[PID] = inst
        pm._register_plugin_hooks_for(PID)
        got = counts()
        check(f"{tag}: 钩子数量 {got}", got == expect, f"expect {expect}")
        # 模拟框架 terminate：按对象身份摘掉已注册的钩子
        for hook in list(registry._plugin_components[PID].hooks):
            event_handler_reg.del_handler(hook)
        pm.plugin_instances.pop(PID, None)

    print("[1] 首次加载")
    cycle("init")

    print("[2] 改配置重新初始化（不重新导入）")
    cycle("config-update")

    print("[3] 从磁盘重载（清模块 + 重新导入）")
    for name in [n for n in list(sys.modules) if n == "main" or n.startswith("main.")]:
        del sys.modules[name]
    cycle("full-reload")

    print()
    print(f"总计 {PASS + FAIL} 条断言：通过 {PASS}，失败 {FAIL}")
    if FAIL:
        sys.exit(1)


if __name__ == "__main__":
    main()
