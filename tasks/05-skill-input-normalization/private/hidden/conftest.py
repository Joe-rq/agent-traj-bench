"""Offline harness: stub the executor import chain not exercised by loader tests."""
import sys
import types


def _install(name, **attrs):
    if name in sys.modules:
        return
    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    sys.modules[name] = module


def pytest_configure(config):
    _install("app.core.llm", chat_completion_stream=None)
    _install(
        "app.core.skill.skill_executor",
        SkillExecutor=object,
        get_skill_executor=lambda: None,
    )
