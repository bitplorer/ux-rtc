"""ux-rtc takes only public names from ux-channel."""

import ast
import importlib
from importlib.resources import files


def test_public_names_only():
    seen = 0
    for module in files("ux_rtc").iterdir():
        if not module.name.endswith(".py"):
            continue
        for node in ast.walk(ast.parse(module.read_text("utf-8"))):
            if isinstance(node, ast.Import):
                assert not any(alias.name.startswith("ux_channel") for alias in node.names), module.name
            elif isinstance(node, ast.ImportFrom) and (node.module or "").startswith("ux_channel"):
                assert node.module.count(".") <= 1, f"{module.name}: {node.module}"
                assert {alias.name for alias in node.names} <= set(importlib.import_module(node.module).__all__)
                seen += 1
    assert seen
