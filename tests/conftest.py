"""Shared fixtures: a sandbox, an in-memory store and a kernel factory."""

from __future__ import annotations

import pytest

from metacog_agent import (
    Guardrail,
    GuardrailPolicy,
    KernelConfig,
    MemoryStore,
    MetacogKernel,
    Sandbox,
)
from metacog_agent.guardrail import approve_all
from metacog_agent.tools import default_registry


@pytest.fixture
def sandbox(tmp_path):
    return Sandbox(tmp_path)


@pytest.fixture
def memory():
    store = MemoryStore(":memory:")
    yield store
    store.close()


@pytest.fixture
def make_kernel(tmp_path, memory):
    def factory(*, approver=approve_all, config=None, policy=None, workspace=None):
        root = workspace or tmp_path
        sb = Sandbox(root)
        guardrail = Guardrail(policy or GuardrailPolicy(), sandbox=sb, approver=approver)
        return MetacogKernel(
            sandbox=sb,
            tools=default_registry(),
            memory=memory,
            guardrail=guardrail,
            config=config or KernelConfig(max_attempts=2),
        )

    return factory


@pytest.fixture
def sales_workspace(tmp_path):
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "sales_2024.txt").write_text("Jan 120\nFeb 90\nMar 210\n", encoding="utf-8")
    return tmp_path
