from pathlib import Path

import pytest

from app.core.skill.skill_loader import SkillLoader, SkillValidationError


def _loader(tmp_path: Path) -> SkillLoader:
    return SkillLoader(tmp_path)


def test_missing_label_defaults_to_name(tmp_path: Path) -> None:
    content = """---
name: missing-label
description: Input without a UI label
inputs:
  - name: text
    required: true
---

Analyze {{text}}"""

    skill = _loader(tmp_path).create_skill("missing-label", content)

    assert skill.inputs is not None
    assert len(skill.inputs) == 1
    assert skill.inputs[0].name == "text"
    assert skill.inputs[0].label == "text"
    assert skill.inputs[0].type == "text"


def test_unknown_input_type_falls_back_to_text(tmp_path: Path) -> None:
    content = """---
name: unknown-type
description: Frontend sends a string type
inputs:
  - name: focus
    type: string
    description: scope
---

Focus on {{focus}}"""

    skill = _loader(tmp_path).create_skill("unknown-type", content)

    assert skill.inputs is not None
    assert len(skill.inputs) == 1
    assert skill.inputs[0].name == "focus"
    assert skill.inputs[0].label == "focus"
    assert skill.inputs[0].type == "text"


def test_valid_labels_and_types_are_preserved(tmp_path: Path) -> None:
    content = """---
name: valid-inputs
description: Fully specified input
inputs:
  - name: text
    label: 输入文本
    type: textarea
---

Analyze {{text}}"""

    skill = _loader(tmp_path).create_skill("valid-inputs", content)

    assert skill.inputs is not None
    assert skill.inputs[0].label == "输入文本"
    assert skill.inputs[0].type == "textarea"


def test_undeclared_placeholder_is_still_rejected(tmp_path: Path) -> None:
    content = """---
name: missing-placeholder
description: Declares one input but uses another
inputs:
  - name: text
    label: 文本
    type: text
---

Analyze {{text}} and {{missing}}"""

    with pytest.raises(SkillValidationError):
        _loader(tmp_path).create_skill("missing-placeholder", content)
