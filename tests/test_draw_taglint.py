"""plugins/draw/taglint：确定性修正与 findings；compile_task 是唯一接入点。"""
from __future__ import annotations

from pathlib import Path

from plugins.draw import taglint
from plugins.draw.backends import novelai as nai

ROOT = Path(__file__).resolve().parents[1]
RULES = taglint.parse_rules({
    "exclusive_groups": [["day", "night"], ["full body", "upper body"]],
    "replacements": {"eyes closed": "closed eyes", "high detail": None},
})


def _rules_of(findings: list[dict]) -> list[tuple[str, str]]:
    return [(f["rule"], f["tag"]) for f in findings]


def test_lint_fixes_deterministic_problems_and_reports_each():
    fixed, findings = taglint.lint(
        ["1girl", "红发", "night", "Eyes_Closed", "closed eyes", "day", "high detail", "1girl", "1.2::smile", "upper body",
         "full body", "1.3::long hair, blue eyes::"], RULES)
    assert fixed == ["1girl", "night", "closed eyes", "1.2::smile", "upper body", "1.3::long hair, blue eyes::"]
    assert _rules_of(findings) == [
        ("cjk", "红发"), ("replace", "Eyes_Closed"), ("duplicate", "closed eyes"), ("exclusive", "day"),
        ("replace", "high detail"), ("duplicate", "1girl"), ("weight_syntax", "1.2::smile"), ("exclusive", "full body"),
    ]


def test_lint_with_empty_rules_returns_clean_input_unchanged():
    tags = ["1girl", "solo", "{long hair}", "0.8::hat::"]
    assert taglint.lint(tags, taglint.TagRules()) == (tags, [])
    text = "1girl，solo, smile"
    assert taglint.lint_text(text, taglint.TagRules()) == (text, [])


def test_compile_task_lints_scene_and_characters_and_records_findings():
    preset = {"positive_prefix": "best quality", "negative_prefix": "lowres", "override_size": "auto",
              "params": {"model": "nai-diffusion-4-5-full"}}
    task = {"scene": "night, 夜晚, best quality, day", "orientation": "portrait",
            "chars": [{"name": "路人", "appear": "red hair, eyes closed, red hair"}]}
    compiled = nai.compile_task(task, preset=preset, known_characters=[], seed=1, rules=RULES)
    params = compiled["payload"]["parameters"]
    assert compiled["payload"]["input"] == compiled["prompt"] == "best quality, night"
    assert params["v4_prompt"]["caption"]["base_caption"] == "best quality, night"
    assert params["characterPrompts"][0]["prompt"] == "red hair, closed eyes"
    assert params["v4_prompt"]["caption"]["char_captions"][0]["char_caption"] == "red hair, closed eyes"
    assert [(f["field"], f["rule"]) for f in compiled["taglint"]] == [
        ("scene", "cjk"), ("scene", "duplicate"), ("scene", "exclusive"),
        ("character:路人", "replace"), ("character:路人", "duplicate"),
    ]
    # V5 的 Text: 段是画面文字，不参与体检
    v5 = {**preset, "params": {"model": "nai-diffusion-5-full"}}
    body = nai.compile_task({**task, "scene": "sign, sign\nText: 你好", "chars": []}, preset=v5, known_characters=[],
                            seed=1, rules=RULES)["payload"]
    assert body["input"].startswith("best quality, sign") and body["input"].endswith("\nText: 你好")


def test_shipped_template_is_valid_and_broken_user_file_falls_back(tmp_path: Path):
    shipped = taglint.load_rules(ROOT)
    assert shipped.exclusive_groups and shipped.replacements
    user = tmp_path / "tools" / "drawtools" / "taglint.yaml"
    user.parent.mkdir(parents=True)
    user.write_text("exclusive_groups: oops\n", encoding="utf-8")
    assert taglint.load_rules(tmp_path) == taglint.TagRules()
