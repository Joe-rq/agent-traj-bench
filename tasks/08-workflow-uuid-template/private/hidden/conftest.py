"""Offline harness: stub heavy infrastructure not exercised by these node tests.

The workflow-node tests only need SkillLoader + ExecutionContext. Importing the
real RAG/LLM/SSRF modules would drag in chromadb, llama-index and network
clients, which are irrelevant to the behavior under test.
"""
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
    _install("app.core.rag", get_rag_pipeline=lambda *a, **k: None)
    _install("app.core.llm", chat_completion_stream=None)
    _install("app.core.feature_flags", is_feature_enabled=lambda *a, **k: False)
    _install("app.core.config", settings=types.SimpleNamespace())
    _install(
        "app.core.skill.skill_executor",
        SkillExecutor=object,
        get_skill_executor=lambda: None,
    )
    _install("app.utils.code_sandbox", execute_python=None)
    _install(
        "app.utils.ssrf_guard",
        create_ssrf_safe_client=None,
        ensure_url_safe=None,
    )
