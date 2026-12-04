"""Verify the UI claim against a static comparison of the real export router."""
import ast
import sys
from pathlib import Path

baseline, candidate = (Path(root) for root in sys.argv[1:])
ui = "apps/previews/src/app/flow/app/workspace/page.tsx"
route = "services/api/app/routers/orgs.py"
before = (baseline / ui).read_text()
after = (candidate / ui).read_text()
diff_before = next(line for line in before.splitlines() if "Download everything stored" in line)
diff_after = next(line for line in after.splitlines() if "Only workspace owners can export" in line)
assert before.replace(diff_before, diff_after, 1) == after
assert "Studio drafts, published flow versions, simulation sessions and test scenarios are not included." in diff_after

before_ast, after_ast = (ast.parse((root / route).read_text()) for root in (baseline, candidate))
before_export, after_export = (
    next(node for node in mod.body if isinstance(node, ast.FunctionDef) and node.name == "export_org")
    for mod in (before_ast, after_ast)
)
assert "everything stored" not in (ast.get_docstring(after_export) or "")
for fn in before_export, after_export:
    doc = fn.body.pop(0)
    assert isinstance(doc, ast.Expr) and isinstance(doc.value, ast.Constant)
assert ast.dump(before_ast) == ast.dump(after_ast), "export behavior changed"
return_keys = next(node.value for node in after_export.body if isinstance(node, ast.Assign)
                   and any(isinstance(t, ast.Name) and t.id == "data" for t in node.targets))
keys = {key.value for key in return_keys.keys if isinstance(key, ast.Constant)}
assert {"workspace_settings", "members", "services", "audit_logs", "voice_test_sessions"} <= keys
assert not {"agent_flows", "agent_flow_versions", "flow_sessions", "flow_tests"} & keys
assert not {"AgentFlow", "AgentFlowVersion", "FlowSession", "FlowTest"} & {
    node.id for node in ast.walk(after_export) if isinstance(node, ast.Name)
}
assert any(isinstance(node, ast.Attribute) and node.attr == "data_export" for node in ast.walk(after_export))
assert any(isinstance(node, ast.Constant) and node.value == "organization.exported" for node in ast.walk(after_export))
print("PASS: UI scope matches exact response and route metadata; only visible copy/docstring changed.")
