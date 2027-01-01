"""
Integration tests for src/server/handlers/chat/ package structure.

Verifies:
- All public symbols importable from the package
- No circular import issues at package load time
- Caller sites (threads.py, automation_executor.py) can import
"""

import importlib
import sys


class TestPackagePublicAPI:
    """Every public symbol must be importable from src.server.handlers.chat."""

    def test_import_astream_agent_workflow(self):
        from src.server.handlers.chat import astream_agent_workflow

        assert callable(astream_agent_workflow)

    def test_import_reconnect_to_workflow_stream(self):
        from src.server.handlers.chat import reconnect_to_workflow_stream

        assert callable(reconnect_to_workflow_stream)

    def test_import_steer_subagent(self):
        from src.server.handlers.chat import steer_subagent

        assert callable(steer_subagent)

    def test_all_matches_exports(self):
        import src.server.handlers.chat as pkg

        expected = {
            "astream_agent_workflow",
            "steer_subagent",
            "reconnect_to_workflow_stream",
        }
        assert set(pkg.__all__) == expected


class TestNoCircularImports:
    """Package loads cleanly when all modules are freshly imported."""

    def test_fresh_import_succeeds(self):
        """Force reimport to detect any circular dependency at load time."""
        # Collect all chat submodule keys before removal
        chat_modules = [
            k
            for k in sys.modules
            if k.startswith("src.server.handlers.chat")
        ]
        saved = {}
        for k in chat_modules:
            saved[k] = sys.modules.pop(k)

        try:
            mod = importlib.import_module("src.server.handlers.chat")
            assert hasattr(mod, "astream_agent_workflow")
        finally:
            # Evict any modules created by the fresh import, restore original
            # modules, and rebind the parent package's ``chat`` attribute so
            # string-targeted monkeypatch calls resolve to the original object.
            for k in list(sys.modules):
                if k.startswith("src.server.handlers.chat"):
                    del sys.modules[k]
            sys.modules.update(saved)
            parent = sys.modules.get("src.server.handlers")
            original_pkg = saved.get("src.server.handlers.chat")
            if parent is not None:
                if original_pkg is not None:
                    parent.chat = original_pkg
                elif hasattr(parent, "chat"):
                    del parent.chat


class TestLoggerName:
    """Logger name is preserved for backward compatibility."""

    def test_request_prep_logger_name(self):
        from src.server.handlers.chat.request_prep import logger

        assert logger.name == "src.server.handlers.chat_handler"
