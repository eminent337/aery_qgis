"""Canonical risk classification for LLM-generated QGIS Python code.

Shared by the executor's audit classifier and the agent's permission gate so
that anything logged as risky is also surfaced for user approval.
"""

from __future__ import annotations

CODE_RISK_RULES = (
    (
        "destructive_project_change",
        (
            "removeMapLayer",
            "removeMapLayers",
            "removeAllMapLayers",
            "removeChildNode",
            "removeChildren",
            "removeLayer(",
            "takeChild(",
            "Project.instance().clear(",
            "project.clear(",
            "deleteFeatures",
            "deleteSelectedFeatures",
            "deleteAttribute",
        ),
        "Code may remove layers, features, or attributes.",
    ),
    (
        "filesystem_delete",
        (
            "os.remove(",
            "os.unlink(",
            "os.rmdir(",
            "shutil.rmtree(",
            ".unlink(",
            ".rmdir(",
        ),
        "Code may delete files or directories from disk.",
    ),
    (
        "shell_execution",
        (
            "os.system(",
            "os.popen(",
            "shell=True",
            "subprocess.",
            "Popen(",
            "os.exec",
            "os.spawn",
            "pty.spawn(",
        ),
        "Code may execute shell commands on the host.",
    ),
    (
        "dynamic_code_execution",
        ("eval(", "exec(", "__import__("),
        "Code may dynamically evaluate or execute strings.",
    ),
)

# Categories that warrant the highest warning level.
HIGH_RISK_CATEGORIES = frozenset(
    {"destructive_project_change", "filesystem_delete", "shell_execution"}
)


def classify_code_risks(code: str) -> list[dict[str, str]]:
    """Return risk categories found in ``code`` (empty list when clean)."""
    risks = []
    for category, needles, message in CODE_RISK_RULES:
        if any(needle in code for needle in needles):
            risks.append({"category": category, "message": message})
    return risks
