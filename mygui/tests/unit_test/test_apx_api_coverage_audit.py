"""Static guard against bypassing the centrally owned APx API proxy."""

import ast
import pathlib
import unittest


PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[2]
PRODUCTION_DIRS = ("core", "devices", "screens", "psu", "dialogs")
# These functions are the narrow lifecycle boundary: health checks and
# connection/teardown bootstrap must touch the raw COM handle themselves.
RAW_HANDLE_BOUNDARIES = {
    "apx_session_health", "connect_apx", "close_apx", "get_apx", "set_apx",
}


def _attribute_root(node):
    while isinstance(node, ast.Attribute):
        node = node.value
    return node.id if isinstance(node, ast.Name) else None


class APxApiCoverageAuditTests(unittest.TestCase):
    def test_raw_handles_are_not_used_for_api_operations_outside_lifecycle(self):
        violations = []
        for directory in PRODUCTION_DIRS:
            root = PROJECT_ROOT / directory
            if not root.exists():
                continue
            for path in root.rglob("*.py"):
                if any(part in {"build", "dist", "__pycache__"} for part in path.parts):
                    continue
                tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
                for function in (n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))):
                    raw_names = set()
                    for node in ast.walk(function):
                        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
                            value = node.value
                            if isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id == "get_apx":
                                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                                raw_names.update(t.id for t in targets if isinstance(t, ast.Name))
                    if not raw_names or function.name in RAW_HANDLE_BOUNDARIES:
                        continue
                    for node in ast.walk(function):
                        if isinstance(node, ast.Attribute) and _attribute_root(node) in raw_names:
                            violations.append(
                                f"{path.relative_to(PROJECT_ROOT)}:{node.lineno} "
                                f"{function.name} uses raw APx handle via {node.attr}"
                            )
        self.assertEqual([], violations, "Use get_apx_api()/execute_apx_operation for SDK calls:\n" + "\n".join(violations))


if __name__ == "__main__":
    unittest.main()
