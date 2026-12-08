"""Import smoke test for finding 5 [P2]: integrations/opencode/adapter_core.py must import.

The module previously had literal backslashes before the opening docstring quotes
(`\\\"\"\"...`), so `python -m py_compile` and ruff failed on line 1. No CI config change:
CI lint/compile simply excludes integrations/opencode; this test guards it from tests/.
"""


def test_adapter_core_imports():
    import integrations.opencode.adapter_core as adapter_core

    assert adapter_core.OpenCodeAdapter is not None
    assert adapter_core.create_adapter is not None
    assert adapter_core.Config is not None
    assert "OpenCodeAdapter" in adapter_core.__all__
    assert "create_adapter" in adapter_core.__all__


def test_adapter_core_docstring_is_a_real_docstring():
    import integrations.opencode.adapter_core as adapter_core

    assert isinstance(adapter_core.__doc__, str)
    assert "OpenCode adapter core" in adapter_core.__doc__
