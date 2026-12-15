"""Specification tests for safe blueprint modernization."""

from __future__ import annotations

import textwrap
from types import SimpleNamespace

import pytest
import yaml
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import service
from homeassistant.helpers.template import TemplateEnvironment
from homeassistant.util import yaml as yaml_util

from custom_components.blueprints_updater.blueprint_validation import (
    _check_math_module_usages,
    _modernize_jinja_expressions,
    _template_blueprint_schema,
    _yaml_has_duplicate_keys,
    _yaml_scalar_spans,
    check_ha_template_ast_compatibility,
    ensure_source_url,
    get_blueprint_schema,
    modernize_legacy_blueprint_yaml,
)
from custom_components.blueprints_updater.const import FunctionalDomain


def test_template_schema_export_priority() -> None:
    """Core may export the preferred schema, only the alternate, or neither."""
    config = SimpleNamespace(TEMPLATE_BLUEPRINT_SCHEMA=dict, BLUEPRINT_SCHEMA=list)
    assert _template_blueprint_schema(config) is dict
    del config.TEMPLATE_BLUEPRINT_SCHEMA
    assert _template_blueprint_schema(config) is list
    del config.BLUEPRINT_SCHEMA
    assert _template_blueprint_schema(config) is None


def test_template_schema_discovery_accepts_wrapped_schema() -> None:
    """Template domain schema is discovered despite probatio wrapping."""
    import homeassistant.components.template.config as template_config

    from custom_components.blueprints_updater.blueprint_validation import (
        BLUEPRINT_SCHEMA as _FALLBACK_SCHEMA,
    )
    from custom_components.blueprints_updater.blueprint_validation import (
        TEMPLATE_BLUEPRINT_SCHEMA as _BV_TEMPLATE_SCHEMA,
    )

    schema = get_blueprint_schema("template")
    core_template_schema = getattr(template_config, "TEMPLATE_BLUEPRINT_SCHEMA", None)
    if callable(core_template_schema):
        # The wrapped Core export must be returned by identity, never the
        # generic fallback schema.
        assert schema is core_template_schema
        assert _BV_TEMPLATE_SCHEMA is core_template_schema
        normalized = schema({"blueprint": {"name": "T", "domain": "template"}, "action": []})
        assert isinstance(normalized, dict)
        assert "action" not in normalized
        assert normalized["actions"] == []
    else:
        alternate = getattr(template_config, "BLUEPRINT_SCHEMA", None)
        assert schema is (alternate if callable(alternate) else _FALLBACK_SCHEMA)
    loaded = yaml_util.parse_yaml(
        modernize_legacy_blueprint_yaml(
            "blueprint:\n  name: T\n  domain: automation\n"
            "action:\n  - service: light.turn_on\n    entity_id: light.x\n"
        )
    )
    assert isinstance(loaded, dict)
    assert loaded["action"][0]["target"] == {"entity_id": "light.x"}


def test_explicit_root_key_ends_action_section() -> None:
    """A separate explicit mapping key terminates even an indentless action list."""
    content = "actions:\n- service: light.turn_on\n? extension\n:\n- service: keep\n"
    assert modernize_legacy_blueprint_yaml(content) == content.replace("service:", "action:", 1)


def test_modernize_aborts_on_service_action_collision() -> None:
    """A mapping with both service and action is left unchanged."""
    content = "action:\n  - service: light.turn_on\n    action: light.turn_off\n"
    assert modernize_legacy_blueprint_yaml(content) == content


def test_deeply_chained_jinja_expression_keeps_original_content() -> None:
    """A chain too deep for the recursive walker modernizes to a no-op.

    The walker recursion must surface as the documented ValueError contract
    (callers keep the original scalar), never as a propagating
    RecursionError out of the modernizer.
    """
    expr = "{{ " + " + ".join(["1"] * 800) + " + math.pi }}"
    content = (
        "blueprint:\n  name: T\n  domain: automation\n"
        "action:\n"
        "  - service: light.turn_on\n"
        f'    data:\n      x: "{expr}"\n'
    )
    result = modernize_legacy_blueprint_yaml(content)
    # The deep scalar is kept byte-identical (no RecursionError escape);
    # unrelated modernizations still apply.
    assert expr in result
    assert "- action: light.turn_on" in result


def test_deeply_chained_jinja_expression_math_check_fails_closed() -> None:
    """The math-usage inspector reports deep chains instead of raising."""
    expr = "{{ " + " + ".join(["1"] * 800) + " + math.pi }}"
    env = TemplateEnvironment(None)
    errors = _check_math_module_usages(env.parse(expr), env)
    assert any("too deeply nested" in error for error in errors)
    deeper = "{{ " + " + ".join(["1"] * 1500) + " + math.pi }}"
    errors = check_ha_template_ast_compatibility(env.parse(deeper), env)
    assert any("too deeply nested" in error for error in errors)


def test_rounding_calls_rewrite_independent_and_nested_spans() -> None:
    """Preserve separators, exact integers, and nested rounding semantics."""
    from custom_components.blueprints_updater.blueprint_validation import (
        _rewrite_floor_ceil_in_expr,
    )

    expr = "[(math).floor(9007199254740993), math.ceil(math.floor(1.5)), math.ceil(2)]"
    assert (
        _rewrite_floor_ceil_in_expr(expr)
        == '[(9007199254740993), ((1.5) | round(0, "floor")), (2)]'
    )
    assert (
        _rewrite_floor_ceil_in_expr("math.floor(-math.ceil(1.5))")
        == '(-((1.5) | round(0, "ceil")))'
    )
    with pytest.raises(ValueError, match="Cannot prove"):
        _rewrite_floor_ceil_in_expr("math.floor(-math.ceil(x))")


def test_deeply_nested_floor_calls_raise_value_error() -> None:
    """Nested math.floor rewrites convert recursion exhaustion to ValueError."""
    from custom_components.blueprints_updater.blueprint_validation import (
        _rewrite_floor_ceil_in_expr,
    )

    nested = "math.floor(" * 1500 + "1" + ")" * 1500
    with pytest.raises(ValueError, match="nested too deeply"):
        _rewrite_floor_ceil_in_expr(nested)


def test_modernize_aborts_on_data_template_collision() -> None:
    """A mapping with both data_template and data is left unchanged."""
    content = (
        "action:\n  - action: light.turn_on\n"
        "    data_template:\n      brightness: 1\n"
        "    data:\n      color_name: red\n"
    )
    assert modernize_legacy_blueprint_yaml(content) == content


def test_escaped_key_spelling_does_not_block_unrelated_rename() -> None:
    r"""Escaped ``f\\u006fo`` is never renamed, so it cannot collide with ``bar``."""
    from custom_components.blueprints_updater.blueprint_validation import (
        _yaml_rename_collides,
    )

    escaped = 'action:\n  - service: light.turn_on\n    "f\\u006fo": 1\n    bar: 2\n'
    assert _yaml_rename_collides(escaped, {"foo": "bar"}) is False
    result = modernize_legacy_blueprint_yaml(escaped, dynamic_replacements={"foo": "bar"})
    assert "action: light.turn_on" in result
    assert '"f\\u006fo": 1' in result
    real = "action:\n  - service: light.turn_on\n    foo: 1\n    bar: 2\n"
    assert _yaml_rename_collides(real, {"foo": "bar"}) is True
    assert modernize_legacy_blueprint_yaml(real, dynamic_replacements={"foo": "bar"}) == real


def test_modernize_collision_check_ignores_payload_mappings() -> None:
    """service/action keys inside a data payload do not abort modernization."""
    content = (
        "action:\n  - service: light.turn_on\n    data:\n      service: kept\n      action: kept\n"
    )
    result = modernize_legacy_blueprint_yaml(content)
    assert result != content
    assert "data:\n      service: kept" in result
    loaded = yaml_util.parse_yaml(result)
    assert isinstance(loaded, dict)
    assert loaded["action"][0]["action"] == "light.turn_on"
    assert loaded["action"][0]["data"] == {"service": "kept", "action": "kept"}


def test_jinja_rewrite_skips_quoted_and_shadowed_references() -> None:
    """Quoted literals and locally bound names are never rewritten."""
    assert _modernize_jinja_expressions("{{ 'math.pi' }}") == "{{ 'math.pi' }}"
    shadowed = "{% set pi = 1 %}{{ math.pi }}"
    assert _modernize_jinja_expressions(shadowed) == shadowed
    shadowed_math = "{% set math = {} %}{{ math.pi }}"
    assert _modernize_jinja_expressions(shadowed_math) == shadowed_math
    assert _modernize_jinja_expressions("{{ math.pi }}") == "{{ pi }}"


def test_jinja_filter_arguments_use_block_exit_scope() -> None:
    """Filter arguments see body assignments; nested-loop sets do not leak."""
    receiver_shadow = (
        "{% filter replace('a', math.pi) %}{% set math={'pi': 'BODY'} %}a{% endfilter %}"
    )
    assert _modernize_jinja_expressions(receiver_shadow) == receiver_shadow
    replacement_shadow = "{% filter replace('a', math.pi) %}{% set pi='BODY' %}a{% endfilter %}"
    assert _modernize_jinja_expressions(replacement_shadow) == replacement_shadow
    unrelated = "{% filter replace('a', math.pi) %}{% set other='x' %}a{% endfilter %}"
    assert _modernize_jinja_expressions(unrelated) == unrelated.replace("math.pi", "pi")
    nested = (
        "{% filter replace('a', math.pi) %}{% for i in [1] %}{% set pi='BODY' %}"
        "{% endfor %}a{% endfilter %}"
    )
    assert _modernize_jinja_expressions(nested) == nested.replace("math.pi", "pi")
    filtered_set = "{% set x | replace('a', math.pi) %}{% set pi='BODY' %}a{% endset %}"
    assert _modernize_jinja_expressions(filtered_set) == filtered_set


def test_jinja_callback_rewrite_uses_only_evaluating_calls() -> None:
    """Callback parameters shadow the global even when omitted."""
    rewritten = (
        "{% macro m() %}{{ caller(value=1, math={'pi': 3}) }}{{ caller() }}{% endmacro %}"
        "{% call(value=math.pi, math=none) m() %}{% endcall %}"
    )
    assert _modernize_jinja_expressions(rewritten) == rewritten
    free = rewritten.replace(", math=none", "").replace(", math={'pi': 3}", "")
    assert _modernize_jinja_expressions(free) == free.replace("math.pi", "pi")
    blocked = (
        "{% macro m() %}{{ caller(math={'pi': 3}) }}{{ caller(value=1) }}{% endmacro %}"
        "{% call(value=math.pi, math=none) m() %}{% endcall %}"
    )
    assert _modernize_jinja_expressions(blocked) == blocked


def test_jinja_macro_default_rewrite_and_detection_agree() -> None:
    """Macro defaults supplied by evaluating calls block detection and rewrite."""
    env = TemplateEnvironment(None)
    blocked = (
        "{% macro m(value=math.pi, math=1) %}{{ value }}{% endmacro %}"
        "{{ m(math={'pi': 3}) }}{{ m(value=1) }}"
    )
    assert _check_math_module_usages(env.parse(blocked), env) == []
    assert _modernize_jinja_expressions(blocked) == blocked
    rewritten = (
        "{% macro m(value=math.pi, math=1) %}{{ value }}{% endmacro %}{{ m(value=1) }}{{ m() }}"
    )
    assert _modernize_jinja_expressions(rewritten) == rewritten


def test_jinja_print_keeps_one_owner_per_tag() -> None:
    """Print arguments share a tag; adjacent expression tags retain their own owners."""
    assert (
        _modernize_jinja_expressions("{% print math.pi, math.e %}{{ math.tau }}{{ math.pi }}")
        == "{% print pi, e %}{{ tau }}{{ pi }}"
    )


def test_macro_default_diagnostic_ignores_shadowed_outer_math() -> None:
    """A later defaulted parameter cannot bind an earlier default."""
    env = TemplateEnvironment(None)
    definition = "{% set math={'pi': 9} %}{% macro m(x=math.pi, math=none) %}{{ x }}{% endmacro %}"
    assert _check_math_module_usages(env.parse(definition + "{{ m() }}"), env)
    assert not _check_math_module_usages(env.parse(definition + "{{ m(x=1) }}"), env)
    assert not _check_math_module_usages(env.parse(definition + "{{ m(x=1, **kw) }}"), env)


def test_jinja_unknown_math_attribute_aborts() -> None:
    """An unbound unknown math attribute raises instead of rewriting."""
    with pytest.raises(ValueError, match="Unresolved"):
        _modernize_jinja_expressions("{{ math.not_a_math_thing }}")


def test_modernize_skips_jinja_in_yaml_comments_and_raw_blocks() -> None:
    """Tags in YAML comments and raw blocks are left unchanged."""
    content = (
        "action:\n  # {{ math.pi }}\n"
        "  - action: light.turn_on\n    data:\n"
        "      note: '{% raw %}{{ math.pi }}{% endraw %}'\n"
        "      eligible: '{{ math.pi }}'\n"
    )
    result = modernize_legacy_blueprint_yaml(content)
    assert "# {{ math.pi }}" in result
    assert "{% raw %}{{ math.pi }}{% endraw %}" in result
    # The eligible expression in a separate field IS modernized.
    assert "eligible: '{{ pi }}'" in result


def test_action_wrap_explicit_target_first_preserves_sequence() -> None:
    """The sequence dash belongs to the action, not the explicit target key."""
    content = "actions:\n  - ? entity_id\n    : light.x\n    action: light.turn_on\n"
    assert yaml.safe_load(modernize_legacy_blueprint_yaml(content)) == {
        "actions": [{"action": "light.turn_on", "target": {"entity_id": "light.x"}}]
    }


def test_action_wrap_target_first_and_standalone_dash() -> None:
    """Target fields wrap only onto their own action, dash lines excluded."""
    content = (
        "action:\n"
        "  - entity_id: light.x\n"
        "    action: light.turn_on\n"
        "  -\n"
        "    action: light.turn_off\n"
    )
    parsed = yaml_util.parse_yaml(modernize_legacy_blueprint_yaml(content))
    assert isinstance(parsed, dict)
    assert parsed["action"][0]["target"] == {"entity_id": "light.x"}
    assert "target" not in parsed["action"][1]


def test_ensure_source_url_replaces_declared_source_both_parity_modes() -> None:
    """Both parity modes persist the approved URL over a declared old one."""
    content = (
        "blueprint:\n  name: Test\n  domain: automation\n"
        "  source_url: https://old.example/test.yaml\n"
    )
    for core_parity in (False, True):
        result = ensure_source_url(
            content, "https://new.example/test.yaml", core_parity=core_parity
        )
        parsed_result = yaml_util.parse_yaml(result)
        assert isinstance(parsed_result, dict)
        assert parsed_result["blueprint"]["source_url"] == ("https://new.example/test.yaml")
        assert "https://old.example/test.yaml" not in result


def test_jinja_import_and_with_bindings_shadow_math() -> None:
    """Import aliases and with-targets shadow math names for rewrite/inspect."""
    imported = "{% import 'formats.html' as math %}{{ math.pi }}"
    assert _modernize_jinja_expressions(imported) == imported
    env = TemplateEnvironment(None)
    assert _check_math_module_usages(env.parse(imported), env) == []
    with_bound = "{% with math={'pi': 3} %}{{ math.pi }}{% endwith %}{{ math.pi }}"
    assert _modernize_jinja_expressions(with_bound) == with_bound.replace(
        "{% endwith %}{{ math.pi }}", "{% endwith %}{{ pi }}"
    )


def test_jinja_macro_body_sees_later_enclosing_bindings() -> None:
    """A macro body may see a binding made after its definition."""
    template = "{% macro m() %}{{ math.pi }}{% endmacro %}{% set pi = 1 %}{{ m() }}"
    result = _modernize_jinja_expressions(template)
    assert "math.pi" in result


def test_deferred_macro_diagnostic_does_not_hide_same_line_outer_reference() -> None:
    """The macro sees a later binding at call time, but the bare load cannot."""
    env = TemplateEnvironment(None)
    template = (
        "{% macro m() %}{{ math.pi }}{% endmacro %}{{ math }}{% set math = {'pi': 3} %}{{ m() }}"
    )
    errors = _check_math_module_usages(env.parse(template), env)
    assert len(errors) == 1
    assert "math.pi" not in errors[0]


def test_jinja_dotted_set_target_does_not_bind() -> None:
    """Setting ns.math does not shadow the bare math receiver."""
    template = "{% set ns.math = {} %}{{ math.pi }}"
    assert _modernize_jinja_expressions(template) == template.replace("math.pi", "pi")


def test_jinja_unresolved_caller_expansion_blocks_default_rewrite() -> None:
    """An unresolved **kwargs caller may supply later params: no rewrite."""
    template = (
        "{% macro m() %}{{ caller(**kwargs) }}{% endmacro %}"
        "{% call(value=math.pi, math=none) m() %}{% endcall %}"
    )
    assert _modernize_jinja_expressions(template) == template


def test_jinja_literal_expansion_supply_blocks_default_rewrite() -> None:
    """A literal **{'math': ...} caller supplies math for evaluating calls."""
    template = (
        "{% macro m() %}{{ caller(**{'math': {'pi': 3}}) }}{% endmacro %}"
        "{% call(value=math.pi, math=none) m() %}{% endcall %}"
    )
    assert _modernize_jinja_expressions(template) == template


def test_jinja_filter_block_inspector_uses_body_scope() -> None:
    """Inspector honors body assignments when evaluating filter arguments."""
    env = TemplateEnvironment(None)
    shadowed = "{% filter replace('a', math.pi) %}{% set math={'pi': 'B'} %}a{% endfilter %}"
    assert _check_math_module_usages(env.parse(shadowed), env) == []
    unshadowed = "{% filter replace('a', math.pi) %}a{% endfilter %}"
    assert _check_math_module_usages(env.parse(unshadowed), env) != []


def test_modernize_int_and_string_keys_are_not_duplicates() -> None:
    """Integer 1 and string '1' keys survive a forced legacy rewrite."""
    content = "action:\n  - service: light.turn_on\n    data:\n      1: one\n      '1': quoted\n"
    result = modernize_legacy_blueprint_yaml(content)
    assert result != content
    parsed = yaml_util.parse_yaml(result)
    assert isinstance(parsed, dict)
    data = parsed["action"][0]["data"]
    assert data[1] == "one"
    assert data["1"] == "quoted"


def test_jinja_block_and_macro_reuse_branches() -> None:
    """Blocks rewrite normally; reused/rebound macros use unknown-call scopes."""
    assert _modernize_jinja_expressions("{% block b %}{{ math.pi }}{% endblock %}") == (
        "{% block b %}{{ pi }}{% endblock %}"
    )
    reused = "{% macro m(v=math.pi) %}{{ v }}{% endmacro %}{{ m }}"
    assert _modernize_jinja_expressions(reused) == reused.replace("math.pi", "pi")
    rebound = "{% macro m(v=math.pi) %}{{ v }}{% endmacro %}{% set m = 1 %}{{ m() }}"
    assert _modernize_jinja_expressions(rebound) == rebound.replace("math.pi", "pi")
    duplicate = (
        "{% macro m(v=math.pi, math=none) %}{{ v }}{% endmacro %}"
        "{% macro m(v=math.pi, math=none) %}{{ v }}{% endmacro %}"
    )
    assert _modernize_jinja_expressions(duplicate) == duplicate


def test_jinja_macro_without_calls_blocks_later_param() -> None:
    """With no known calls, later parameters may be supplied: no rewrite."""
    template = "{% macro m(value=math.pi, math=none) %}{{ value }}{% endmacro %}"
    assert _modernize_jinja_expressions(template) == template


def test_modernize_dynamic_collision_and_trigger_collision_abort() -> None:
    """Dynamic rename collisions and platform/trigger pairs abort modernization."""
    dynamic_content = "action:\n  - action: light.turn_on\n    old_key: 1\n    new_key: 2\n"
    assert (
        modernize_legacy_blueprint_yaml(
            dynamic_content, dynamic_replacements={"old_key": "new_key"}
        )
        == dynamic_content
    )
    trigger_content = "trigger:\n  - platform: state\n    trigger: device\n    entity_id: light.x\n"
    assert modernize_legacy_blueprint_yaml(trigger_content) == trigger_content


def test_indentless_action_keeps_section_until_next_root_key() -> None:
    """An indentless item keeps its siblings eligible, including for collisions."""
    content = (
        "actions:\n- action: light.turn_on\n  data_template:\n    brightness: 1\n"
        "other-key:\n  data_template: untouched\n"
    )
    assert modernize_legacy_blueprint_yaml(content) == content.replace("data_template:", "data:", 1)
    collision = content.replace("other-key:", "  data: {}\nother-key:")
    assert modernize_legacy_blueprint_yaml(collision) == collision


def test_indentless_service_inside_quoted_alias_is_not_a_key() -> None:
    """Only actual mapping keys are eligible for action renames."""
    content = 'actions:\n- alias: "first\n- service: unchanged"\n- service: light.turn_on\n'
    assert modernize_legacy_blueprint_yaml(content) == content.replace(
        "service: light", "action: light"
    )


def test_collision_projection_uses_raw_root_spelling() -> None:
    """Only sections the emitter enters can introduce a planned collision."""
    content = (
        "trigger:\n  - platform: time\n    at: '10:00:00'\n"
        '"act\\u0069ons":\n  - event: example\n    alias: Test\n'
    )
    replacements = {"alias": "event"}
    result = modernize_legacy_blueprint_yaml(content, dynamic_replacements=replacements)
    assert "trigger: time" in result
    assert "alias: Test" in result
    ordinary = content.replace('"act\\u0069ons"', "actions")
    assert modernize_legacy_blueprint_yaml(ordinary, dynamic_replacements=replacements) == ordinary


def test_action_wrap_protects_trailing_block_scalar_without_newline() -> None:
    """A trailing block scalar stays last and intact when wrapping targets."""
    content = (
        "action:\n  - action: light.turn_on\n    entity_id: light.x\n"
        "    alias: |\n      Multi\n      line"
    )
    parsed = yaml_util.parse_yaml(modernize_legacy_blueprint_yaml(content))
    assert isinstance(parsed, dict)
    first = parsed["action"][0]
    assert first["target"] == {"entity_id": "light.x"}
    original = yaml_util.parse_yaml(content)
    assert isinstance(original, dict)
    assert first["alias"] == original["action"][0]["alias"]


def test_action_wrap_indentless_target_with_trailing_block_scalar() -> None:
    """Indentless first target fields move the dash and protect the scalar tail."""
    content = (
        "action:\n- entity_id: light.x\n  action: light.turn_on\n  alias: |\n    Multi\n    line"
    )
    parsed = yaml_util.parse_yaml(modernize_legacy_blueprint_yaml(content))
    assert isinstance(parsed, dict)
    first = parsed["action"][0]
    assert first["action"] == "light.turn_on"
    assert first["target"] == {"entity_id": "light.x"}
    original = yaml_util.parse_yaml(content)
    assert isinstance(original, dict)
    assert first["alias"] == original["action"][0]["alias"]


def test_jinja_nonstring_literal_expansion_key_blocks_rewrite() -> None:
    """A ** mapping with non-string keys is an unresolved expansion."""
    template = (
        "{% macro m() %}{{ caller(**{1: 2}) }}{% endmacro %}"
        "{% call(value=math.pi, math=none) m() %}{% endcall %}"
    )
    assert _modernize_jinja_expressions(template) == template


def test_jinja_for_inline_test_and_from_import_in_filter_body() -> None:
    """Inline for-tests rewrite; from-import in a filter body shadows math."""
    template = "{% for i in xs if i == math.pi %}{{ i }}{% endfor %}"
    assert _modernize_jinja_expressions(template) == template.replace("math.pi", "pi")
    filtered = "{% filter replace('a', math.pi) %}{% from 'x' import math %}a{% endfilter %}"
    assert _modernize_jinja_expressions(filtered) == filtered


def test_jinja_literal_list_expansion_supply_blocks_rewrite() -> None:
    """A literal *[...] caller expansion supplies positional parameters."""
    template = (
        "{% macro m() %}{{ caller(*[{'pi': 3}]) }}{% endmacro %}"
        "{% call(math, value=math.pi) m() %}{% endcall %}"
    )
    assert _modernize_jinja_expressions(template) == template


def test_modernize_dynamic_trigger_collision_aborts() -> None:
    """A dynamic rename colliding in a trigger mapping aborts modernization."""
    from custom_components.blueprints_updater.blueprint_validation import (
        _yaml_rename_collides,
    )

    # Only the dynamic collision is present: no platform/trigger pair.
    content = "trigger:\n  - old_key: 1\n    new_key: 2\n"
    assert _yaml_rename_collides(content, {"old_key": "new_key"}) is True
    assert (
        modernize_legacy_blueprint_yaml(content, dynamic_replacements={"old_key": "new_key"})
        == content
    )
    # Non-colliding control: the predicate distinguishes the two cases and
    # the rename proceeds.
    control = "trigger:\n  - old_key: 1\n    other_key: 2\n"
    assert _yaml_rename_collides(control, {"old_key": "new_key"}) is False
    assert (
        modernize_legacy_blueprint_yaml(control, dynamic_replacements={"old_key": "new_key"})
        == "trigger:\n  - new_key: 1\n    other_key: 2\n"
    )


def test_jinja_mixed_bound_round_calls_abort() -> None:
    """Mixing bound and unbound round calls cannot be rewritten safely."""
    template = "{% set floor = 1 %}{{ math.floor(x) + math.ceil(y) }}"
    with pytest.raises(ValueError, match="Mixed bound"):
        _modernize_jinja_expressions(template)


def test_modernize_still_modernizes_normal_legacy_blueprint() -> None:
    """The ordinary legacy shape modernizes end to end."""
    content = (
        "blueprint:\n  name: Legacy\n  domain: automation\n"
        "trigger:\n  - platform: template\n    value_template: '{{ math.floor(1.5) == 1 }}'\n"
        "action:\n  - service: light.turn_on\n    entity_id: light.x\n"
        "    data_template:\n      note: '{{ math.floor(1.5) }}'\n"
    )
    result = modernize_legacy_blueprint_yaml(content, FunctionalDomain.AUTOMATION)
    assert result != content
    parsed = yaml_util.parse_yaml(result)
    assert isinstance(parsed, dict)
    # Only the action can receive a caller-supplied variable named math.
    assert parsed["trigger"][0]["value_template"] == '{{ ((1.5) | round(0, "floor")) == 1 }}'
    action = parsed["action"][0]
    assert action["action"] == "light.turn_on"
    assert action["target"] == {"entity_id": "light.x"}
    assert action["data"]["note"] == "{{ math.floor(1.5) }}"


def test_jinja_whitespace_around_dot_modernizes() -> None:
    """`math . pi` rewrites; spaced attribute chains do not."""
    assert _modernize_jinja_expressions("{{ math . pi }}") == "{{ pi }}"
    assert _modernize_jinja_expressions("{{ math. pi }}") == "{{ pi }}"
    assert _modernize_jinja_expressions("{{ obj . math . pi }}") == "{{ obj . math . pi }}"
    assert _modernize_jinja_expressions("{{ obj.math.pi }}") == "{{ obj.math.pi }}"


@pytest.mark.parametrize(
    "expression",
    [
        "'ok' if true else missing()",
        "missing() if false else 1",
        "false and missing()",
        "true or missing()",
    ],
)
def test_unreachable_jinja_calls(expression: str) -> None:
    """Dead calls are harmless, but reachable and conditional calls still matter."""
    env = TemplateEnvironment(None)
    assert not _check_math_module_usages(env.parse("{{ " + expression + " }}"), env)
    assert _check_math_module_usages(env.parse("{{ flag and missing() }}"), env)
    assert _check_math_module_usages(env.parse("{{ missing() if true else 1 }}"), env)
    assert (
        _modernize_jinja_expressions("{{ math.pi if true else math.tau }}")
        == "{{ pi if true else tau }}"
    )


def test_dead_outer_macro_does_not_invoke_nested_helpers() -> None:
    """Only live callers of a nested macro contribute binding requirements."""
    env = TemplateEnvironment(None)
    source = (
        "{% macro inner() %}{{ helper() }}{% endmacro %}"
        "{% macro middle() %}{{ inner() }}{% endmacro %}"
        "{% macro outer() %}{{ middle() }}{% endmacro %}"
        "{{ false and outer() }}"
    )
    assert not _check_math_module_usages(env.parse(source), env)
    assert _check_math_module_usages(env.parse(source + "{{ inner() }}"), env)
    assert _check_math_module_usages(env.parse(source + "{{ outer() }}"), env)


@pytest.mark.parametrize("condition", ["true", "false %}{% elif true", "flag"])
def test_jinja_definite_callable_after_if(condition: str) -> None:
    """Only reachable branches contribute to definite callable bindings."""
    env = TemplateEnvironment(None)
    source = "{% if " + condition + " %}{% set render = dict %}{% endif %}{{ render(x=1).x }}"
    assert bool(_check_math_module_usages(env.parse(source), env)) == (condition == "flag")


@pytest.mark.parametrize(
    "fallback",
    [
        "{% if helper is undefined %}{% set helper = dict %}{% endif %}",
        "{% if helper is defined %}{% else %}{% set helper = dict %}{% endif %}",
        "{% if helper is not defined %}{% set helper = dict %}{% endif %}",
    ],
)
def test_jinja_callable_fallback(fallback: str) -> None:
    """Both the supplied callable and its fallback reach later direct and macro calls."""
    env = TemplateEnvironment(None)
    source = "{% macro m() %}{{ helper() }}{% endmacro %}" + fallback + "{{ helper() }}{{ m() }}"
    assert not _check_math_module_usages(env.parse(source), env)


def test_runtime_callable_guard_is_local() -> None:
    """Jinja's undefined object is callable, so the guard must also prove existence."""
    env = TemplateEnvironment(None)
    unguarded = "{{ helper(x) if helper is callable else x }}"
    assert _check_math_module_usages(env.parse(unguarded), env)
    guarded = "{{ helper(x) if helper is defined and helper is callable else x }}"
    assert not _check_math_module_usages(env.parse(guarded), env)
    assert _check_math_module_usages(env.parse(guarded + "{{ helper(x) }}"), env)


def test_jinja_cond_expr_references_align_in_source_order() -> None:
    """CondExpr references record in textual (source) order."""
    assert _modernize_jinja_expressions("{{ math.pi if math.tau else 0 }}") == (
        "{{ pi if tau else 0 }}"
    )


def test_jinja_explicit_empty_else_keeps_tag_alignment() -> None:
    """Explicit empty else branches count as textual tags."""
    assert (
        _modernize_jinja_expressions("{% for i in xs %}{{ i }}{% else %}{% endfor %}{{ math.pi }}")
        == "{% for i in xs %}{{ i }}{% else %}{% endfor %}{{ pi }}"
    )
    assert (
        _modernize_jinja_expressions("{% if xs %}{{ xs }}{% else %}{% endif %}{{ math.pi }}")
        == "{% if xs %}{{ xs }}{% else %}{% endif %}{{ pi }}"
    )


def test_jinja_macro_sees_later_enclosing_frame_bindings() -> None:
    """Later bindings in enclosing macro/for frames shadow macro bodies."""
    nested = (
        "{% macro outer() %}{% macro inner() %}{{ math.pi }}{% endmacro %}"
        "{% set math = namespace(x=1) %}{{ inner() }}{% endmacro %}{{ outer() }}"
    )
    assert _modernize_jinja_expressions(nested) == nested
    looped = (
        "{% for i in [1] %}{% macro m() %}{{ math.pi }}{% endmacro %}"
        "{% set math = namespace(x=1) %}{{ m() }}{% endfor %}"
    )
    assert _modernize_jinja_expressions(looped) == looped
    # Sibling scopes are excluded: the other macro may still rewrite.
    sibling = (
        "{% macro a() %}{% set math = namespace(x=1) %}{{ math.x }}{% endmacro %}"
        "{% macro b() %}{{ math.pi }}{% endmacro %}{{ a() }}{{ b() }}"
    )
    assert "{{ pi }}" in _modernize_jinja_expressions(sibling)


def test_jinja_filter_body_if_all_branches_assign_is_definite() -> None:
    """Filter args see a name as definite only when every branch assigns it."""
    env = TemplateEnvironment(None)
    all_branches = (
        "{% filter replace('a', math.pi) %}{% if xs %}{% set math={'pi':'B'} %}"
        "{% else %}{% set math={'pi':'C'} %}{% endif %}a{% endfilter %}"
    )
    assert _check_math_module_usages(env.parse(all_branches), env) == []
    assert _modernize_jinja_expressions(all_branches) == all_branches
    one_branch = (
        "{% filter replace('a', math.pi) %}{% if xs %}{% set math={'pi':'B'} %}"
        "{% endif %}a{% endfilter %}"
    )
    assert _check_math_module_usages(env.parse(one_branch), env) != []
    assert _modernize_jinja_expressions(one_branch) == one_branch
    pi_one_branch = (
        "{% filter replace('a', math.pi) %}{% if xs %}{% set pi=9 %}{% endif %}a{% endfilter %}"
    )
    assert _check_math_module_usages(env.parse(pi_one_branch), env) != []
    assert _modernize_jinja_expressions(pi_one_branch) == pi_one_branch


def test_jinja_macro_default_earlier_defaulted_param_blocks_rewrite() -> None:
    """Either parameter position shadows math for rewrite purposes."""
    earlier = "{% macro m(math={'pi': 9}, x=math.pi) %}{{ x }}{% endmacro %}{{ m() }}"
    assert _modernize_jinja_expressions(earlier) == earlier
    later = "{% macro m(x=math.pi, math={'pi': 9}) %}{{ x }}{% endmacro %}{{ m() }}"
    assert _modernize_jinja_expressions(later) == later


def test_jinja_macro_conditional_body_assignment_blocks_rewrite() -> None:
    """A conditional body-local ``set`` may-binds references after the branch."""
    conditional_math = (
        "{% macro m() %}{% if true %}{% set math={'pi': 9} %}{% endif %}"
        "{{ math.pi }}{% endmacro %}{{ m() }}"
    )
    assert _modernize_jinja_expressions(conditional_math) == conditional_math
    conditional_attr = (
        "{% macro m() %}{% if true %}{% set pi=9 %}{% endif %}{{ math.pi }}{% endmacro %}{{ m() }}"
    )
    assert _modernize_jinja_expressions(conditional_attr) == conditional_attr


def test_jinja_macro_default_earlier_required_param_blocks_rewrite() -> None:
    """Unknown/alias calls may supply earlier required params to defaults."""
    aliased = (
        "{% macro m(math, x=math.pi) %}{{ x }}{% endmacro %}{% set f = m %}{{ f(namespace(pi=9)) }}"
    )
    assert _modernize_jinja_expressions(aliased) == aliased
    uncalled = "{% macro m(math, x=math.pi) %}{{ x }}{% endmacro %}"
    assert _modernize_jinja_expressions(uncalled) == uncalled


def test_jinja_scalars_have_independent_scopes() -> None:
    """Assignments in one YAML scalar do not bind references in another."""
    content = (
        "action:\n  - action: light.turn_on\n    data:\n"
        "      a: '{% set math = namespace(pi=9) %}{{ math.pi }}'\n"
        "      b: '{{ math.pi }}'\n"
    )
    result = modernize_legacy_blueprint_yaml(content)
    parsed = yaml_util.parse_yaml(result)
    assert isinstance(parsed, dict)
    data = parsed["action"][0]["data"]
    assert data["a"] == "{% set math = namespace(pi=9) %}{{ math.pi }}"
    assert data["b"] == "{{ pi }}"


def test_jinja_decoded_double_quoted_escapes_modernize() -> None:
    """YAML-decoded escapes are parsed as the text they decode to."""
    content = (
        "action:\n  - action: light.turn_on\n    data:\n"
        '      note: "{% set x = \\"cad\\" %}{{ math.pi }}"\n'
    )
    result = modernize_legacy_blueprint_yaml(content)
    parsed = yaml_util.parse_yaml(result)
    assert isinstance(parsed, dict)
    assert parsed["action"][0]["data"]["note"] == '{% set x = "cad" %}{{ pi }}'


def test_scalar_with_yamlish_control_escapes_modernizes() -> None:
    """DEL escapes round-trip, so sibling scalars are not reverted with it."""
    content = (
        "action:\n  - action: light.turn_on\n    data:\n"
        '      note: "a\\u007f {{ math.pi }}"\n'
        '      clean: "{{ math.pi }}"\n'
    )
    result = modernize_legacy_blueprint_yaml(content)
    parsed = yaml_util.parse_yaml(result)
    assert isinstance(parsed, dict)
    assert parsed["action"][0]["data"]["note"] == "a\x7f {{ pi }}"
    assert parsed["action"][0]["data"]["clean"] == "{{ pi }}"


def test_modernize_chained_dynamic_renames_proceed() -> None:
    """One-pass rename projection allows a->b together with b->c."""
    from custom_components.blueprints_updater.blueprint_validation import (
        _yaml_rename_collides,
    )

    content = "trigger:\n  - a: 1\n    b: 2\n"
    assert _yaml_rename_collides(content, {"a": "b", "b": "c"}) is False
    assert (
        modernize_legacy_blueprint_yaml(content, dynamic_replacements={"a": "b", "b": "c"})
        == "trigger:\n  - b: 1\n    c: 2\n"
    )


def test_rename_collision_ignores_input_default_mapping() -> None:
    """An input default is not an action merely because ``default`` is a segment."""
    content = (
        "blueprint:\n  name: T\n  domain: automation\n"
        "  input:\n    x:\n      default:\n"
        "        service: light.turn_on\n        action: light.turn_off\n"
        "action:\n  - service: light.turn_on\n"
    )
    result = modernize_legacy_blueprint_yaml(content)
    parsed = yaml_util.parse_yaml(result)
    assert isinstance(parsed, dict)
    # The genuine action modernizes; the unrelated default is untouched.
    assert parsed["action"][0] == {"action": "light.turn_on"}
    assert parsed["blueprint"]["input"]["x"]["default"] == {
        "service": "light.turn_on",
        "action": "light.turn_off",
    }


def test_trigger_rename_colliding_with_int_key_aborts() -> None:
    """A rename emitting plain ``01`` collides with int key ``1`` as constructed."""
    content = (
        "blueprint:\n  name: T\n  domain: automation\n"
        "trigger:\n  - platform: state\n    foo: a\n    1: b\n"
    )
    assert modernize_legacy_blueprint_yaml(content, dynamic_replacements={"foo": "01"}) == content
    # Quoted ``"1"`` stays a distinct string key and must not collide.
    quoted = content.replace("    1: b\n", '    "1": b\n')
    renamed = modernize_legacy_blueprint_yaml(quoted, dynamic_replacements={"foo": "1"})
    parsed = yaml_util.parse_yaml(renamed)
    assert isinstance(parsed, dict)
    assert parsed["trigger"][0] == {"trigger": "state", 1: "a", "1": "b"}
    # Keys the loader cannot construct fall back to raw (tag, value) identity.
    from custom_components.blueprints_updater.blueprint_validation import (
        _yaml_has_duplicate_keys,
    )

    assert _yaml_has_duplicate_keys("x:\n  !!int abc: 1\n  !!int abc: 2\n") is True
    assert _yaml_has_duplicate_keys("x:\n  !!int abc: 1\n  !!str abc: 2\n") is False


def test_block_scalar_hash_line_is_not_a_yaml_comment() -> None:
    """A ``#`` Jinja line inside a block scalar keeps its binding; no rewrite."""
    content = (
        "action:\n  - action: light.turn_on\n    data:\n      note: |\n"
        "        # {% set math = namespace(pi=3) %}\n        {{ math.pi }}\n"
    )
    assert modernize_legacy_blueprint_yaml(content) == content


def test_rewritten_scalar_preserves_nel_character() -> None:
    """Re-encoded scalars keep U+0085 identical through a YAML round trip."""
    content = (
        'action:\n  - action: light.turn_on\n    data:\n      note: "a\\u0085b {{ math.pi }}"\n'
    )

    def _note(text: str) -> str:
        parsed = yaml_util.parse_yaml(text)
        assert isinstance(parsed, dict)
        action = parsed["action"]
        assert isinstance(action, list)
        first = action[0]
        assert isinstance(first, dict)
        data = first["data"]
        assert isinstance(data, dict)
        note = data["note"]
        assert isinstance(note, str)
        return note

    original = _note(content)
    result = modernize_legacy_blueprint_yaml(content)
    rewritten = _note(result)
    assert rewritten == original.replace("math.pi", "pi")
    assert "\x85" in rewritten


def test_floor_rewrite_rejects_expansion_and_keyword_args() -> None:
    """Starred/keyword math.floor forms abort the rewrite instead of emitting invalid Jinja."""
    for template in ("{{ math.floor(*args) }}", "{{ math.floor(**kw) }}", "{{ math.floor(x=1) }}"):
        with pytest.raises(ValueError, match="math\\.floor"):
            _modernize_jinja_expressions(template)
    # End to end the scalar is left unchanged rather than rewritten invalidly.
    content = (
        'action:\n  - action: light.turn_on\n    data:\n      note: "{{ math.floor(*args) }}"\n'
    )
    assert modernize_legacy_blueprint_yaml(content) == content
    assert (
        _modernize_jinja_expressions("{{ math . floor(1.5) }}")
        == '{{ ((1.5) | round(0, "floor")) }}'
    )
    assert _modernize_jinja_expressions("{{ math.floor(-(9007199254740993)) }}") == (
        "{{ (-(9007199254740993)) }}"
    )
    for literal in ("1_000.5", "1.2_5e-1_0", "1_0e2", "-(1.5)", "+((1.5))"):
        assert _modernize_jinja_expressions("{{ math.floor(" + literal + ") }}") == (
            "{{ ((" + literal + ') | round(0, "floor")) }}'
        )
    # Valid positional arguments are still unsafe unless their value is known.
    for argument in ("a == b", "f(x=1)", "2 ** 53 + 1", "1e500", "1e5_00", "-(x)"):
        with pytest.raises(ValueError, match="preserves this operand"):
            _modernize_jinja_expressions("{{ math.floor(" + argument + ") }}")


def test_rounding_accepts_only_proven_float_filter_results() -> None:
    """A float filter must cover the whole operand and have a safe fallback."""
    assert _modernize_jinja_expressions("{{ math.floor(math.ceil(1.5) | float(0)) }}") == (
        '{{ ((((1.5) | round(0, "ceil")) | float(0)) | round(0, "floor")) }}'
    )
    with pytest.raises(ValueError, match="preserves this operand"):
        _modernize_jinja_expressions("{{ math.floor(math.ceil(x) | float(0)) }}")
    assert _modernize_jinja_expressions("{{ math.floor(states('sensor.x') | float(0)) }}") == (
        """{{ ((states('sensor.x') | float(0)) | round(0, "floor")) }}"""
    )
    for operand in ("value | float(9007199254740993)", "2 ** 53 + (value | float(0) | int)"):
        with pytest.raises(ValueError, match="preserves this operand"):
            _modernize_jinja_expressions("{{ math.ceil(" + operand + ") }}")


def test_rounding_rejects_overridden_float_filter() -> None:
    """An override can return an integer that Core's round cannot represent exactly."""
    env = TemplateEnvironment(None)
    source = "{{ math.floor(2 | float(0)) }}"
    assert _modernize_jinja_expressions(source, env=env) == (
        '{{ ((2 | float(0)) | round(0, "floor")) }}'
    )
    env.filters["float"] = lambda value, default: 9007199254740993
    with pytest.raises(ValueError, match="preserves this operand"):
        _modernize_jinja_expressions(source, env=env)


def test_escaped_rounding_receiver_does_not_round_computed_integer() -> None:
    """Decoding the YAML scalar must not bypass the rounding safety check."""
    content = 'action:\n  - delay: "{{ math\\u002efloor(2 ** 53 + 1) }}"\n'
    assert modernize_legacy_blueprint_yaml(content) == content


def test_jinja_log_of_large_integer_is_not_modernized() -> None:
    """Core's implicit float conversion is not equivalent to Python's math.log."""
    template = "{{ math.log(2 ** 4096) + math.pi }}"
    assert _modernize_jinja_expressions(template) == template.replace("math.pi", "pi")
    env = TemplateEnvironment(None)
    errors = _check_math_module_usages(env.parse(template), env)
    assert any("converts its operands to floats" in error for error in errors)


def test_event_action_modernizes_payload_but_preserves_literal_event_name() -> None:
    """Only event data is templated by Core."""
    content = (
        "action:\n"
        "  - event: 'example_{{ math . pi }}'\n"
        "    event_data:\n"
        "      event: '{{ math . pi }}'\n"
    )
    assert yaml.safe_load(modernize_legacy_blueprint_yaml(content))["action"] == [
        {"event": "example_{{ math . pi }}", "event_data": {"event": "{{ pi }}"}}
    ]


def test_modernization_preserves_trigger_ids_and_stop_reasons() -> None:
    """Literal identifiers and trace text stay unchanged beside a rendered template."""
    content = (
        "triggers:\n"
        "  - trigger: template\n"
        "    id: 'alarm_{{ math . pi }}'\n"
        "    value_template: '{{ math . pi > 3 }}'\n"
        "actions:\n"
        "  - stop: 'alarm_{{ math . pi }}'\n"
    )
    parsed = yaml.safe_load(modernize_legacy_blueprint_yaml(content))
    assert parsed["triggers"][0]["id"] == "alarm_{{ math . pi }}"
    assert parsed["triggers"][0]["value_template"] == "{{ pi > 3 }}"
    assert parsed["actions"][0]["stop"] == "alarm_{{ math . pi }}"


def test_macro_call_after_later_assignment_is_not_flagged() -> None:
    """A macro invoked after ``math`` is bound later is not reported unavailable."""
    env = TemplateEnvironment(None)
    bound_at_call = (
        "{% macro m() %}{{ math.pi }}{% endmacro %}{% set math = namespace(pi=3) %}{{ m() }}"
    )
    assert _check_math_module_usages(env.parse(bound_at_call), env) == []
    called_before = (
        "{% macro m() %}{{ math.pi }}{% endmacro %}{{ m() }}{% set math = namespace(pi=3) %}"
    )
    assert _check_math_module_usages(env.parse(called_before), env) != []


def test_macro_invocations_require_reachable_unguarded_calls() -> None:
    """Only reachable calls without proof of a captured binding need a diagnostic."""
    env = TemplateEnvironment(None)
    macro = "{% macro m() %}{{ helper() }}{% endmacro %}"
    late = "{% set helper = dict %}{{ m() }}"
    guarded = "{% if flag %}{% set helper = dict %}{% endif %}"
    invoke = "{% if helper is defined %}{{ m() }}{% endif %}"
    for body in (
        "{{ false and m() }}",
        "{{ m() if false else 'ok' }}" + late,
        "{% if false %}{{ m() }}{% endif %}" + late,
        guarded + invoke,
    ):
        assert not _check_math_module_usages(env.parse(macro + body), env)
    for body in (
        "{{ m() if flag else 'ok' }}" + late,
        guarded + invoke + "{{ m() }}",
        "{% with helper = dict %}" + invoke + "{% endwith %}",
    ):
        assert _check_math_module_usages(env.parse(macro + body), env)


def test_macro_caller_local_binding_does_not_suppress_diagnostic() -> None:
    """Bindings visible only in the caller's frame never reach the macro."""
    env = TemplateEnvironment(None)
    caller_param = (
        "{% macro m() %}{{ math.pi }}{% endmacro %}"
        "{% macro outer(math) %}{{ m() }}{% endmacro %}{{ outer(namespace(pi=3)) }}"
    )
    assert _check_math_module_usages(env.parse(caller_param), env) != []
    caller_set = (
        "{% macro m() %}{{ math.pi }}{% endmacro %}"
        "{% macro outer() %}{% set math = namespace(pi=3) %}{{ m() }}{% endmacro %}{{ outer() }}"
    )
    assert _check_math_module_usages(env.parse(caller_set), env) != []
    caller_with = (
        "{% macro m() %}{{ math.pi }}{% endmacro %}"
        "{% with math = namespace(pi=3) %}{{ m() }}{% endwith %}"
    )
    assert _check_math_module_usages(env.parse(caller_with), env) != []


def test_scalar_offsets_account_for_literal_feff() -> None:
    """A literal U+FEFF inside a scalar must not shift the splice offsets."""
    from custom_components.blueprints_updater.blueprint_validation import (
        _modernize_yaml_scalar_values,
    )

    content = (
        "blueprint:\n  name: T\naction:\n  - action: light.turn_on\n"
        "    data:\n      note: a\ufeff{{ math.pi }}\n"
    )
    result = _modernize_yaml_scalar_values(content)
    loaded = yaml_util.parse_yaml(result)
    assert isinstance(loaded, dict)
    assert loaded["action"][0]["data"]["note"] == "a\ufeff{{ pi }}"


def test_input_tagged_scalar_is_not_rewritten() -> None:
    """An ``!input`` value keeps its tag and is never emitted as a template."""
    from custom_components.blueprints_updater.blueprint_validation import (
        _modernize_yaml_scalar_values,
    )

    content = (
        "blueprint:\n  name: T\naction:\n  - action: light.turn_on\n"
        '    data:\n      note: !input "{{ math.pi }}"\n'
    )
    assert _modernize_yaml_scalar_values(content) == content


def test_cr_only_block_scalar_header_is_rewritten() -> None:
    """CR-only block-scalar headers rewrite like LF headers, keeping CR."""
    from custom_components.blueprints_updater.blueprint_validation import (
        _modernize_yaml_scalar_values,
    )

    content = (
        "blueprint:\r  name: T\raction:\r  - action: light.turn_on\r"
        "    data:\r      note: |\r        {{ math.pi }}\r"
    )
    result = _modernize_yaml_scalar_values(content)
    assert result != content
    assert "\r" in result
    loaded = yaml_util.parse_yaml(result)
    assert isinstance(loaded, dict)
    assert loaded["action"][0]["data"]["note"] == "{{ pi }}\n"


def test_line_separator_scalars_round_trip() -> None:
    """U+2028/U+2029 re-encode so the decoded value survives a round trip."""
    from custom_components.blueprints_updater.blueprint_validation import (
        _encode_rewritten_yaml_scalar,
    )

    for char in ("\u2028", "\u2029"):
        value = "a" + char + "{{ math.pi }}"
        for style in (None, "'", '"'):
            encoded = _encode_rewritten_yaml_scalar(style, value)
            decoded = yaml_util.parse_yaml(f"x: {encoded}")
            assert isinstance(decoded, dict)
            assert decoded["x"] == value


def test_extension_statements_align_modernization() -> None:
    """``{% break %}``/``{% continue %}``/``{% do %}`` tags keep alignment."""
    assert (
        _modernize_jinja_expressions(
            "{% for i in x %}{% if i %}{% break %}{% endif %}{{ math.pi }}{% endfor %}"
        )
        == "{% for i in x %}{% if i %}{% break %}{% endif %}{{ pi }}{% endfor %}"
    )
    assert (
        _modernize_jinja_expressions("{% for i in x %}{% continue %}{{ math.pi }}{% endfor %}")
        == "{% for i in x %}{% continue %}{{ pi }}{% endfor %}"
    )


def test_do_statement_modernization_aligned() -> None:
    """``{% do %}`` tags keep alignment where HA registers the extension."""
    # ``{% do %}`` needs HA's expression-statement extension, absent from
    # TemplateEnvironment on older Core versions; skip only this case.
    from jinja2.exceptions import TemplateSyntaxError

    try:
        TemplateEnvironment(None).from_string("{% set l = [] %}{% do l.append(1) %}")
    except TemplateSyntaxError:
        pytest.skip("do extension not registered in this HA version")
    assert (
        _modernize_jinja_expressions("{% set l = [] %}{% do l.append(math.pi) %}{{ math.e }}")
        == "{% set l = [] %}{% do l.append(pi) %}{{ e }}"
    )


@pytest.mark.parametrize("binding", ["math: {pi: 9}", "pi: 9", "other: 9"])
def test_merged_variables_shadow_math(binding: str) -> None:
    """Inline merges bind the same names as direct variable entries."""
    text = (
        f"variables:\n  <<: [{{{binding}}}]\n"
        "action:\n  - event: test\n    event_data:\n      note: '{{ math . pi }}'\n"
    )
    expected = "{{ pi }}" if binding == "other: 9" else "{{ math . pi }}"
    assert expected in modernize_legacy_blueprint_yaml(text)


@pytest.mark.parametrize("section", ["variables", "trigger_variables"])
def test_root_merge_binding_scope(section: str) -> None:
    """Only attach-time bindings shadow a trigger's own template."""
    result = modernize_legacy_blueprint_yaml(
        "blueprint:\n  name: T\n  domain: automation\n"
        f"<<: {{{section}: {{math: {{pi: 9}}}}}}\n"
        "trigger:\n  - platform: template\n    value_template: '{{ math . pi }}'\n"
        "action:\n  - event: test\n    event_data:\n      note: '{{ math . pi }}'\n"
    )
    assert "note: '{{ math . pi }}'" in result
    trigger = "{{ pi }}" if section == "variables" else "{{ math . pi }}"
    assert f"value_template: '{trigger}'" in result


@pytest.mark.parametrize("override", ["", "triggers: []\n"])
def test_root_merge_trigger_scope(override: str) -> None:
    """Only effective triggers contribute their run variables."""
    content = (
        "<<:\n  triggers:\n    - trigger: state\n      variables:\n        math: 9\n"
        f"{override}"
        "actions:\n  - event: test\n    event_data:\n      note: '{{ math.pi }}'\n"
    )
    expected = "{{ pi }}" if override else "{{ math.pi }}"
    assert expected in modernize_legacy_blueprint_yaml(content)


def test_automation_variables_shadow_math_module() -> None:
    """A user ``variables.math`` is preserved instead of rewritten to ``pi``."""
    content = (
        "blueprint:\n  name: T\n  domain: automation\n"
        "variables:\n  math:\n    pi: 3\n"
        "action:\n  - action: light.turn_on\n"
        '    data:\n      note: "{{ math.pi }}"\n'
    )
    result = modernize_legacy_blueprint_yaml(content)
    assert "{{ math.pi }}" in result
    assert "{{ pi }}" not in result


@pytest.mark.parametrize("eol", ["\n", "\r\n", "\r"])
def test_rename_collision_uses_original_tag_for_unchanged_keys(eol: str) -> None:
    """``!!str 1`` does not block a rename to int ``01``; ``!!int '1'`` does."""
    from custom_components.blueprints_updater.blueprint_validation import (
        _yaml_rename_collides,
    )

    def wrap(body: str) -> str:
        """Wrap mapping keys under an action item."""
        return ("blueprint:\n  name: T\naction:\n  - action: light.turn_on\n" + body).replace(
            "\n", eol
        )

    assert _yaml_rename_collides(wrap("    1: a\n    foo: b\n"), {"foo": "01"}) is True
    assert _yaml_rename_collides(wrap("    !!str 1: a\n    foo: b\n"), {"foo": "01"}) is False
    assert _yaml_rename_collides(wrap("    '1': a\n    foo: b\n"), {"foo": "01"}) is False
    assert _yaml_rename_collides(wrap("    !!int '1': a\n    foo: b\n"), {"foo": "01"}) is True


def test_autoescape_block_scope_does_not_leak_assignments() -> None:
    """Assignments inside ``{% autoescape %}`` do not bind after the block."""
    env = TemplateEnvironment(None)
    text = (
        "{% autoescape true %}{% set math = {'pi': 3} %}{{ math.pi }}{% endautoescape %}"
        "{{ math.pi }}"
    )
    errors = _check_math_module_usages(env.parse(text), env)
    assert errors, "reference after the block must be reported unavailable"
    assert _modernize_jinja_expressions(text) == (
        "{% autoescape true %}{% set math = {'pi': 3} %}{{ math.pi }}{% endautoescape %}{{ pi }}"
    )
    # A reference inside the block still sees the block-local binding.
    inside_only = "{% autoescape true %}{% set math = {'pi': 3} %}{{ math.pi }}{% endautoescape %}"
    assert _modernize_jinja_expressions(inside_only) == inside_only


def test_macro_call_unresolved_kwargs_do_not_suppress_math() -> None:
    """An unresolved ``**kw`` expansion must not mark ``math`` supplied."""
    env = TemplateEnvironment(None)
    unresolved = "{% macro m(value=math.pi, math=none) %}{{ value }}{% endmacro %}{{ m(**kw) }}"
    assert _check_math_module_usages(env.parse(unresolved), env)
    # The rewrite stays conservative: ``**kw`` may supply ``math`` at
    # runtime, so the default expression is left untouched.
    assert _modernize_jinja_expressions(unresolved) == unresolved
    explicit = (
        "{% macro m(value=math.pi, math=none) %}{{ value }}{% endmacro %}{{ m(math={'pi': 3}) }}"
    )
    assert _check_math_module_usages(env.parse(explicit), env) == []
    assert _modernize_jinja_expressions(explicit) == explicit
    literal_expansion = (
        "{% macro m(value=math.pi, math=none) %}{{ value }}{% endmacro %}"
        "{{ m(**{'math': {'pi': 3}}) }}"
    )
    assert _check_math_module_usages(env.parse(literal_expansion), env) == []
    assert _modernize_jinja_expressions(literal_expansion) == literal_expansion


def test_macro_call_in_else_branch_ignores_if_branch_assignment() -> None:
    """An ``{% else %}`` call must not see the ``{% if %}`` branch's set."""
    env = TemplateEnvironment(None)
    text = (
        "{% macro m() %}{{ math.pi }}{% endmacro %}"
        "{% if x %}{% set math = {'pi': 9} %}{% else %}{{ m() }}{% endif %}"
    )
    assert _check_math_module_usages(env.parse(text), env)
    assert "{{ pi }}" in _modernize_jinja_expressions(text)


def test_alias_scalar_marks_and_key_types() -> None:
    """Recursive aliases share nodes; key aliases retain the anchor's scalar type."""
    text = 'x: &x [*x]\ny: "{{ math.pi }}"\n'
    assert [text[start:end] for start, end in _yaml_scalar_spans(text)] == [
        "x",
        "y",
        '"{{ math.pi }}"',
    ]
    keys = "key: &k on\nmapping:\n  *k : x\n  true: y\n"
    assert _yaml_has_duplicate_keys(keys)
    assert not _yaml_has_duplicate_keys(keys.replace("&k on", '&k "on"'))


@pytest.mark.parametrize("count", [1, 2, 3])
def test_folded_scalar_blank_line_runs(count: int) -> None:
    """A folded rewrite preserves the entire decoded newline run."""
    text = (
        "action:\n  - event: test.event\n    event_data:\n      note: >-\n"
        "        {{ math.pi }}\n" + "\n" * count + "        ordinary\n"
    )
    result = yaml.safe_load(modernize_legacy_blueprint_yaml(text))
    assert result["action"][0]["event_data"]["note"] == "{{ pi }}" + "\n" * count + "ordinary"


def test_folded_block_scalar_uses_decoded_value() -> None:
    """Folded ``>`` scalars modernize from decoded text, not physical lines."""
    from custom_components.blueprints_updater.blueprint_validation import (
        _modernize_yaml_scalar_values,
    )

    content = (
        "action:\n"
        "  - event: test.event\n    event_data:\n"
        "      note: >\n"
        '        {{ "a\\\n'
        '        b" ~ math.pi }}\n'
    )
    result = _modernize_yaml_scalar_values(content)
    parsed = yaml_util.parse_yaml(result)
    assert isinstance(parsed, dict)
    note = parsed["action"][0]["event_data"]["note"]
    assert isinstance(note, str)
    original = yaml_util.parse_yaml(content)
    assert isinstance(original, dict)
    original_note = original["action"][0]["event_data"]["note"]
    assert isinstance(original_note, str)
    assert note == original_note.replace("math.pi", "pi")


@pytest.mark.parametrize("header", [" >2-", "\n        >2-"])
def test_folded_explicit_indent_preserves_first_line_extra_indent(header: str) -> None:
    """An explicit ``>2-`` keeps indentation beyond the declared base.

    The first content line sits deeper than the declared block indent,
    so its extra spaces belong to the decoded value. Rebuilding with
    that line's physical indent as the base would double them and the
    exact-value check would discard the edit entirely.
    """
    from custom_components.blueprints_updater.blueprint_validation import (
        _modernize_yaml_scalar_values,
    )

    content = (
        "trigger:\n  - trigger: time\n    at: '10:00:00'\n"
        "action:\n"
        "  - action: light.turn_on\n"
        "    data:\n"
        f"      note:{header}\n"
        "          {{ math.pi }}\n"
        "        ordinary\n"
    )
    result = _modernize_yaml_scalar_values(content)
    assert "{{ pi }}" in result
    parsed = yaml_util.parse_yaml(result)
    assert isinstance(parsed, dict)
    assert parsed["action"][0]["data"]["note"] == "  {{ pi }}\nordinary"


def test_yaml_rename_preflight_shares_emitter_eligibility() -> None:
    """Indentless sequence keys participate in both renames and collision checks."""
    from custom_components.blueprints_updater.blueprint_validation import (
        _yaml_rename_collides,
    )

    mixed = (
        "blueprint:\n  name: T\n  domain: automation\n"
        "trigger:\n"
        "- platform: state\n"
        "  trigger: other.thing\n"
        "action:\n"
        "  - service: light.turn_off\n"
        "    entity_id: light.x\n"
    )
    assert _yaml_rename_collides(mixed, None) is True
    assert modernize_legacy_blueprint_yaml(mixed) == mixed

    safe = "triggers:\n- platform: state\naction:\n-   service: light.turn_off\n    alias: Test\n"
    assert modernize_legacy_blueprint_yaml(safe) == safe.replace("platform:", "trigger:").replace(
        "service:", "action:"
    )

    indented_collision = (
        "blueprint:\n  name: T\n  domain: automation\n"
        "action:\n"
        "  - service: light.turn_on\n"
        "    action: other.thing\n"
    )
    assert _yaml_rename_collides(indented_collision, None) is True
    assert modernize_legacy_blueprint_yaml(indented_collision) == indented_collision


def test_preceding_variables_action_binds_for_later_scalars() -> None:
    """A preceding ``variables:`` action preserves a user ``math`` later."""
    from custom_components.blueprints_updater.blueprint_validation import (
        _modernize_yaml_scalar_values,
    )

    # ``stop:`` reasons are literals in Home Assistant, so the control
    # scalar lives in a rendered ``event_data`` field instead.
    bound_first = (
        "actions:\n"
        "  - variables:\n"
        "      math:\n"
        "        pi: 3\n"
        "  - event: test.event\n"
        "    event_data:\n"
        '      note: "{{ math.pi }}"\n'
    )
    assert _modernize_yaml_scalar_values(bound_first) == bound_first
    event_first = (
        "actions:\n"
        "  - event: test.event\n"
        "    event_data:\n"
        '      note: "{{ math.pi }}"\n'
        "  - variables:\n"
        "      math:\n"
        "        pi: 3\n"
    )
    assert "{{ pi }}" in _modernize_yaml_scalar_values(event_first)


def test_variables_mapping_entries_bind_sequentially() -> None:
    """An initializer sees preceding entries only, never its own name."""
    from custom_components.blueprints_updater.blueprint_validation import (
        _modernize_yaml_scalar_values,
    )

    math_first = 'actions:\n  - variables:\n      math:\n        pi: 3\n      a: "{{ math.pi }}"\n'
    assert _modernize_yaml_scalar_values(math_first) == math_first
    a_first = 'actions:\n  - variables:\n      a: "{{ math.pi }}"\n      math:\n        pi: 3\n'
    assert "{{ pi }}" in _modernize_yaml_scalar_values(a_first)


def test_response_variable_binds_only_after_producing_action() -> None:
    """``response_variable`` binds later actions, not its own templates."""
    from custom_components.blueprints_updater.blueprint_validation import (
        _modernize_yaml_scalar_values,
    )

    same_action = (
        "action:\n"
        "  - service: light.turn_on\n"
        "    response_variable: math\n"
        "    data:\n"
        '      note: "{{ math.pi }}"\n'
    )
    assert "{{ pi }}" in _modernize_yaml_scalar_values(same_action)
    later_action = (
        "action:\n"
        "  - service: light.turn_on\n"
        "    response_variable: math\n"
        "  - event: test.event\n"
        "    event_data:\n"
        '      note: "{{ math.pi }}"\n'
    )
    assert _modernize_yaml_scalar_values(later_action) == later_action


def test_nested_branch_variables_may_bind_for_later_actions() -> None:
    """A conditional branch's ``variables:`` may-bind later enclosing actions."""
    from custom_components.blueprints_updater.blueprint_validation import (
        _modernize_yaml_scalar_values,
    )

    branched = (
        "action:\n"
        "  - if:\n"
        "      - condition: template\n"
        "        value_template: '{{ true }}'\n"
        "    then:\n"
        "      - variables:\n"
        "          math:\n"
        "            pi: 3\n"
        "  - event: test.event\n"
        "    event_data:\n"
        '      note: "{{ math.pi }}"\n'
    )
    assert _modernize_yaml_scalar_values(branched) == branched
    before_branch = (
        "action:\n"
        "  - event: test.event\n"
        "    event_data:\n"
        '      note: "{{ math.pi }}"\n'
        "  - if:\n"
        "      - condition: template\n"
        "        value_template: '{{ true }}'\n"
        "    then:\n"
        "      - variables:\n"
        "          math:\n"
        "            pi: 3\n"
    )
    assert "{{ pi }}" in _modernize_yaml_scalar_values(before_branch)


def test_scalar_preceding_names_helpers_handle_malformed_input() -> None:
    """Preceding-action collection tolerates bad YAML and odd shapes."""
    from custom_components.blueprints_updater.blueprint_validation import (
        _modernize_yaml_scalar_values,
        _scalar_preceding_action_names,
    )

    assert _scalar_preceding_action_names("invalid: [") == {}
    assert _scalar_preceding_action_names("- just\n- a\n- list\n") == {}
    int_key_doc = (
        "blueprint:\n  name: T\n  domain: script\n"
        "sequence:\n"
        "  - variables:\n"
        "      1: x\n"
        "      math:\n"
        "        pi: 3\n"
        '  - event: test.event\n    event_data:\n      note: "{{ math.pi }}"\n'
    )
    assert _modernize_yaml_scalar_values(int_key_doc) == int_key_doc


def test_folded_scalar_skip_paths_and_crlf() -> None:
    """Folded scalars without markers, bound names, or broken tags skip."""
    from custom_components.blueprints_updater.blueprint_validation import (
        _modernize_yaml_scalar_values,
    )

    action = "action:\n  - event: test.event\n    event_data:\n      note: >\n        "
    blueprint = "blueprint:\n  name: T\n  domain: automation\n"
    plain = blueprint + action + "plain text\n"
    assert _modernize_yaml_scalar_values(plain) == plain
    broken = blueprint + action + "{{ math.pi }\n"
    assert _modernize_yaml_scalar_values(broken) == broken
    bound = blueprint + "variables:\n  math:\n    pi: 3\n" + action + "{{ math.pi }}\n"
    assert _modernize_yaml_scalar_values(bound) == bound
    crlf = (action + "{{ math.pi }}\n").replace("\n", "\r\n")
    result = _modernize_yaml_scalar_values(crlf)
    assert "{{ pi }}" in result


def test_folded_candidate_decode_verification() -> None:
    """Rebuilt folded scalars are accepted only when they decode exactly."""
    from custom_components.blueprints_updater.blueprint_validation import (
        _action_trigger_scalar_records,
        _verified_folded_offsets,
    )

    content = (
        "blueprint:\n  name: T\n  domain: automation\n"
        "action:\n  - event: test.event\n    event_data:\n"
        "      note: >\n        {{ math.pi }}\n"
    )
    start, end, _node, _run_time = next(
        record for record in _action_trigger_scalar_records(content) if record[2].style == ">"
    )
    assert _verified_folded_offsets(content, {start: "{{ math.pi }}\n"}) == {start}
    assert not _verified_folded_offsets(content, {start: "{{ pi }}\n"})
    assert not _verified_folded_offsets(
        content[:start] + "> [\n" + content[end:], {start: "{{ math.pi }}\n"}
    )


def test_scope_without_modifier_child_still_aligns() -> None:
    """A Scope node without a modifier child keeps owner alignment."""
    from jinja2 import nodes as jinja_nodes

    from custom_components.blueprints_updater.blueprint_validation import (
        _TemplateScopeWalker,
    )

    env = TemplateEnvironment(None)
    parsed = env.parse("{% autoescape true %}x{% endautoescape %}")
    scope_node = next(parsed.find_all(jinja_nodes.Scope))
    output_node = env.parse("{{ math.pi }}").body[0]
    scope_node.body = [output_node]
    walker = _TemplateScopeWalker(env)
    walker.run(scope_node)
    assert walker.tag_sites


def test_modernize_legacy_yaml_error_handlers_revert(monkeypatch) -> None:
    """Invalid input and invalid candidates revert to the original text."""
    from custom_components.blueprints_updater import blueprint_validation as validation_module

    invalid = "blueprint: ["
    assert modernize_legacy_blueprint_yaml(invalid) == invalid

    def broken_scalar_values(
        text: str,
        domain: FunctionalDomain | str | None = None,
        env: TemplateEnvironment | None = None,
    ) -> str:
        """Simulate a scalar rewrite producing invalid YAML."""
        return "broken: [\n"

    original = "blueprint:\n  name: T\n  domain: automation\naction:\n  - service: light.turn_on\n"
    monkeypatch.setattr(validation_module, "_modernize_yaml_scalar_values", broken_scalar_values)
    assert modernize_legacy_blueprint_yaml(original) == original


def test_scalar_modernization_only_swallows_yaml_errors(monkeypatch) -> None:
    """A non-YAML parse failure propagates instead of reverting silently."""
    from custom_components.blueprints_updater import blueprint_validation as validation_module

    def failing_parse(_text):
        """Simulate an unrelated loader failure."""
        raise RuntimeError("loader exploded")

    monkeypatch.setattr(validation_module.yaml_util, "parse_yaml", failing_parse)
    content = _blueprint_with_actions(
        '  - event: test.event\n    event_data:\n      note: "{{ math.pi }}"\n'
    )
    with pytest.raises(RuntimeError, match="loader exploded"):
        validation_module._modernize_yaml_scalar_values(content)


def test_include_tag_rewrites_its_template_expression() -> None:
    """Include tags own their sites so alignment and rewrite both work."""
    assert _modernize_jinja_expressions("{% include math.pi %}") == "{% include pi %}"
    mixed = "{% include math.pi %}{{ math.pi }}"
    assert _modernize_jinja_expressions(mixed) == "{% include pi %}{{ pi }}"


def test_bang_tag_keys_resolve_like_the_composer() -> None:
    """Non-specific ! keys duplicate resolved keys; !!str keys stay distinct."""
    from custom_components.blueprints_updater.blueprint_validation import (
        _yaml_has_duplicate_keys,
    )

    assert _yaml_has_duplicate_keys("a:\n  ! foo: 1\n  foo: 2\n") is True
    assert _yaml_has_duplicate_keys("a:\n  ! 1: x\n  1: y\n") is True
    assert _yaml_has_duplicate_keys("a:\n  ! on: x\n  true: y\n") is True
    assert _yaml_has_duplicate_keys("a:\n  !!str 1: x\n  1: y\n") is False


def test_constructor_value_error_reverts_to_original() -> None:
    """A PyYAML constructor ValueError leaves only this blueprint unchanged."""
    content = (
        "blueprint:\n  name: T\n  domain: automation\n"
        "action:\n  - service: light.turn_on\n    entity_id: light.x\nwhen: 2024-02-30\n"
    )
    assert modernize_legacy_blueprint_yaml(content) == content


def test_macro_conditional_binding_blocks_rewrite() -> None:
    """A conditional assignment before the call keeps math.pi in the macro."""
    after = (
        "{% macro m() %}{{ math.pi }}{% endmacro %}"
        "{% if x %}{% set math = {} %}{% endif %}{{ m() }}"
    )
    assert _modernize_jinja_expressions(after) == after
    before = (
        "{% macro m() %}{{ math.pi }}{% endmacro %}{{ m() }}"
        "{% if x %}{% set math = {} %}{% endif %}"
    )
    assert _modernize_jinja_expressions(before) == before.replace("math.pi", "pi", 1)
    attr_after = (
        "{% macro m() %}{{ math.pi }}{% endmacro %}{% if x %}{% set pi = 1 %}{% endif %}{{ m() }}"
    )
    assert _modernize_jinja_expressions(attr_after) == attr_after


def test_nested_macro_call_uses_invocation_frame() -> None:
    """Nested calls resolve through the enclosing macro's invocation state."""
    after_set = (
        "{% macro inner() %}{{ math.pi }}{% endmacro %}"
        "{% macro outer() %}{{ inner() }}{% endmacro %}"
        "{% set math = {} %}{{ outer() }}"
    )
    assert _modernize_jinja_expressions(after_set) == after_set
    before_set = (
        "{% macro inner() %}{{ math.pi }}{% endmacro %}"
        "{% macro outer() %}{{ inner() }}{% endmacro %}"
        "{{ outer() }}{% set math = {} %}"
    )
    assert _modernize_jinja_expressions(before_set) == before_set.replace("math.pi", "pi", 1)
    never_called = (
        "{% macro inner() %}{{ math.pi }}{% endmacro %}"
        "{% macro outer() %}{{ inner() }}{% endmacro %}"
        "{% set math = {} %}"
    )
    assert _modernize_jinja_expressions(never_called) == never_called


def test_variables_input_action_shadows_later_references() -> None:
    """An unresolved !input variables action blocks later math rewrites."""
    content = (
        "blueprint:\n  input:\n    my_vars:\n      default: {}\n"
        "action:\n  - variables: !input my_vars\n"
        '  - service: light.turn_on\n    data:\n      note: "{{ math.pi }}"\n'
    )
    parsed = yaml_util.parse_yaml(modernize_legacy_blueprint_yaml(content))
    assert isinstance(parsed, dict)
    assert parsed["action"][1] == {"action": "light.turn_on", "data": {"note": "{{ math.pi }}"}}
    before = (
        "blueprint:\n  input:\n    my_vars:\n      default: {}\n"
        'action:\n  - service: light.turn_on\n    data:\n      note: "{{ math.pi }}"\n'
        "  - variables: !input my_vars\n"
    )
    parsed_before = yaml_util.parse_yaml(modernize_legacy_blueprint_yaml(before))
    assert isinstance(parsed_before, dict)
    assert parsed_before["action"][0] == {"action": "light.turn_on", "data": {"note": "{{ pi }}"}}


def test_renamed_parent_payload_keys_do_not_collide() -> None:
    """Service/action beneath a parent renamed to data stay payload keys."""
    from custom_components.blueprints_updater.blueprint_validation import (
        _yaml_rename_collides,
    )

    content = (
        "action:\n  - action: light.turn_on\n    custom_data:\n"
        "      service: payload_svc\n      action: payload_action\n"
    )
    assert _yaml_rename_collides(content, {"custom_data": "data"}) is False
    result = modernize_legacy_blueprint_yaml(content, dynamic_replacements={"custom_data": "data"})
    assert "    data:\n" in result
    assert "service: payload_svc" in result
    # A genuine action-mapping collision is still rejected.
    colliding = "action:\n  - service: light.turn_on\n    action: light.turn_off\n"
    assert _yaml_rename_collides(colliding, {"custom_data": "data"}) is True


def test_nested_macro_split_calls_keep_diagnostic() -> None:
    """Definite enclosing bindings require presence at every call site."""
    env = TemplateEnvironment(None)
    split = (
        "{% macro inner() %}{{ math.pi }}{% endmacro %}"
        "{% macro outer() %}{{ inner() }}{% endmacro %}"
        "{{ outer() }}{% set math = {} %}{{ outer() }}"
    )
    assert _check_math_module_usages(env.parse(split), env) != []
    assert _modernize_jinja_expressions(split) == split
    all_after = (
        "{% macro inner() %}{{ math.pi }}{% endmacro %}"
        "{% macro outer() %}{{ inner() }}{% endmacro %}"
        "{% set math = {} %}{{ outer() }}{{ outer() }}"
    )
    assert _check_math_module_usages(env.parse(all_after), env) == []
    assert _modernize_jinja_expressions(all_after) == all_after


def test_document_level_input_variables_block_scalar_rewrite() -> None:
    """Document ``variables: !input`` shadows later scalars; known scope rewrites."""
    for key in ("variables", "trigger_variables"):
        content = (
            "blueprint:\n  name: T\n  domain: automation\n"
            "  input:\n    my_vars:\n      default:\n        math:\n          pi: 3\n"
            f"{key}: !input my_vars\n"
            "action:\n  - service: light.turn_on\n"
            '    data:\n      note: "{{ math.pi }}"\n'
        )
        parsed = yaml_util.parse_yaml(modernize_legacy_blueprint_yaml(content))
        assert isinstance(parsed, dict)
        assert parsed["action"][0] == {"action": "light.turn_on", "data": {"note": "{{ math.pi }}"}}
    unshadowed = (
        "variables:\n  other:\n    nested: 1\n"
        "action:\n  - service: light.turn_on\n"
        '    data:\n      note: "{{ math.pi }}"\n'
    )
    parsed_unshadowed = yaml_util.parse_yaml(modernize_legacy_blueprint_yaml(unshadowed))
    assert isinstance(parsed_unshadowed, dict)
    assert parsed_unshadowed["action"][0]["data"]["note"] == "{{ pi }}"


@pytest.mark.parametrize("line_break", ["\n", "\r\n", "\r", "\x85"])
def test_folded_strip_scalar_keeps_separator_before_sibling(line_break) -> None:
    """A ``>-`` scalar rewrites while its sibling key stays separate."""
    content = (
        "action:\n  - service: light.turn_on\n    data:\n"
        "      note: >-\n        {{ math.pi }}\n\n\n      clean: ok\n"
    ).replace("\n", line_break)
    parsed = yaml_util.parse_yaml(modernize_legacy_blueprint_yaml(content))
    assert isinstance(parsed, dict)
    assert parsed["action"][0]["data"] == {"note": "{{ pi }}", "clean": "ok"}
    eof = (
        "action:\n  - action: light.turn_on\n    data:\n      note: >-\n        {{ math.pi }}"
    ).replace("\n", line_break)
    parsed_eof = yaml_util.parse_yaml(modernize_legacy_blueprint_yaml(eof))
    assert isinstance(parsed_eof, dict)
    assert parsed_eof["action"][0]["data"]["note"] == "{{ pi }}"


def test_dynamic_rename_to_invalid_timestamp_reverts_to_original() -> None:
    """A rename target the YAML date constructor rejects reverts cleanly."""
    content = (
        "blueprint:\n  name: T\n  domain: automation\n"
        "action:\n  - action: light.turn_on\n    entity_id: light.x\n    foo: 1\n"
    )
    assert (
        modernize_legacy_blueprint_yaml(content, dynamic_replacements={"foo": "2020-02-30"})
        == content
    )
    with_scalar = content.replace("foo: 1", "foo: '{{ math.pi }}'")
    assert (
        modernize_legacy_blueprint_yaml(with_scalar, dynamic_replacements={"foo": "2020-02-30"})
        == with_scalar
    )
    valid = modernize_legacy_blueprint_yaml(content, dynamic_replacements={"foo": "2020-02-29"})
    assert "2020-02-29:" in valid


def test_jinja_macro_conditional_local_beats_future_enclosing_assignment() -> None:
    """A conditional body-local ``set`` shadows a later outer assignment."""
    conditional = (
        "{% macro m() %}{% if true %}{% set math={'pi': 9} %}{% endif %}"
        "{{ math.pi }}{% endmacro %}{{ m() }}{% set math={'pi': 1} %}"
    )
    assert _modernize_jinja_expressions(conditional) == conditional
    outer_only = "{% macro m() %}{{ math.pi }}{% endmacro %}{{ m() }}{% set math={'pi': 1} %}"
    assert _modernize_jinja_expressions(outer_only) == outer_only.replace("math.pi", "pi", 1)


def test_payload_sequence_mappings_do_not_bind_later_actions() -> None:
    """Payload ``variables`` mappings are data, not executable bindings."""
    payload = (
        "action:\n"
        "  - event: test.event\n"
        "    event_data:\n"
        "      - variables:\n"
        "          math:\n"
        "            pi: 9\n"
        "  - action: light.turn_on\n"
        "    data:\n"
        '      note: "{{ math.pi }}"\n'
    )
    assert "{{ pi }}" in modernize_legacy_blueprint_yaml(payload)
    genuine = (
        payload.replace(
            "  - event: test.event\n    event_data:\n      - variables:",
            "  - variables:",
        )
        .replace("          math:", "      math:")
        .replace("            pi: 9", "        pi: 9")
    )
    assert "{{ math.pi }}" in modernize_legacy_blueprint_yaml(genuine)


def test_jinja_macro_param_shadows_outer_name_in_default_errors() -> None:
    """An omitted shadowed parameter makes the default receiver unavailable."""
    env = TemplateEnvironment(None)
    omitted = "{% set math={'pi': 9} %}{% macro m(math, x=math.pi) %}{{ x }}{% endmacro %}{{ m() }}"
    assert _check_math_module_usages(env.parse(omitted), env) != []
    supplied = omitted.replace("{{ m() }}", "{{ m({'pi': 9}) }}")
    assert _check_math_module_usages(env.parse(supplied), env) == []
    body = "{% macro m(math) %}{{ math.pi }}{% endmacro %}{{ m() }}"
    assert _modernize_jinja_expressions(body) == body


def test_service_input_tag_wraps_legacy_target() -> None:
    """``service: !input`` keeps its tag while sibling targets wrap."""
    content = (
        "blueprint:\n  name: T\n  domain: automation\n"
        "action:\n  - service: !input svc\n    entity_id: light.x\n"
    )
    output = modernize_legacy_blueprint_yaml(content)
    assert "- action: !input svc" in output
    assert "target:" in output
    root_only = "blueprint:\n  name: T\n  domain: automation\naction: !input acts\n"
    assert "target:" not in modernize_legacy_blueprint_yaml(root_only)


def test_response_variable_input_binds_unknown_to_following_actions() -> None:
    """``response_variable: !input`` reserves the name for later actions only."""
    content = (
        "action:\n"
        "  - action: light.turn_on\n"
        "    data:\n"
        '      note: "{{ math.pi }}"\n'
        "    response_variable: !input math\n"
        "  - action: light.turn_on\n"
        "    data:\n"
        '      note: "{{ math.pi }}"\n'
    )
    output = modernize_legacy_blueprint_yaml(content)
    parsed = yaml_util.parse_yaml(output)
    assert isinstance(parsed, dict)
    assert parsed["action"][0]["data"]["note"] == "{{ pi }}"
    assert parsed["action"][1]["data"]["note"] == "{{ math.pi }}"


def test_repeat_until_sees_sequence_bindings() -> None:
    """``repeat.until`` sees sequence bindings (until-only fixture)."""
    content = (
        "action:\n"
        "  - repeat:\n"
        "      until:\n"
        "        - condition: template\n"
        '          value_template: "{{ math.pi }}"\n'
        "      sequence:\n"
        "        - action: light.turn_on\n"
        "          data:\n"
        '            note: "{{ math.pi }}"\n'
        "        - variables:\n"
        "            math:\n"
        "              pi: 9\n"
        "  - action: light.turn_on\n"
        "    data:\n"
        '      note: "{{ math.pi }}"\n'
    )
    output = modernize_legacy_blueprint_yaml(content)
    # The until template and the first body item (loop-carried binding)
    # keep user math; the modernizer changes no field in this fixture.
    assert 'value_template: "{{ math.pi }}"' in output
    assert output.count("{{ math.pi }}") == 3
    assert "{{ pi }}" not in output


def test_parallel_branches_account_for_sibling_writes() -> None:
    """Concurrent writes can affect earlier branches but not precede themselves."""
    content = (
        "actions:\n"
        "  - parallel:\n"
        "      - sequence:\n"
        "          - delay: 1\n"
        '          - event: test\n            event_data:\n              value: "{{ math . pi }}"\n'
        "      - sequence:\n"
        '          - event: test\n            event_data:\n              value: "{{ math.pi }}"\n'
        "          - variables:\n              math:\n                pi: 9\n"
        '  - event: test\n    event_data:\n      value: "{{ math.pi }}"\n'
    )
    parsed = yaml_util.parse_yaml(modernize_legacy_blueprint_yaml(content))
    assert isinstance(parsed, dict)
    branches = parsed["actions"][0]["parallel"]
    assert branches[0]["sequence"][1]["event_data"]["value"] == "{{ math . pi }}"
    assert branches[1]["sequence"][0]["event_data"]["value"] == "{{ pi }}"
    assert parsed["actions"][1]["event_data"]["value"] == "{{ math.pi }}"


def test_disabled_action_does_not_export_bindings() -> None:
    """Only a static false guard rules out the assignment entirely."""
    content = (
        "actions:\n  - variables:\n      math:\n        pi: 9\n    enabled: false\n"
        "  - event: test\n    event_data:\n      value: '{{ math.pi }}'\n"
    )
    assert "{{ pi }}" in modernize_legacy_blueprint_yaml(content)
    dynamic = content.replace("false", "'{{ enabled }}'")
    assert "{{ math.pi }}" in modernize_legacy_blueprint_yaml(dynamic)


def test_choose_branches_do_not_share_bindings() -> None:
    """Only actions following choose can see bindings from any of its options."""
    content = (
        "actions:\n"
        "  - choose:\n"
        '      - conditions: "{{ true }}"\n'
        "        sequence:\n"
        "          - variables:\n              math:\n                pi: 9\n"
        '      - conditions: "{{ math.pi > 0 }}"\n'
        "        sequence:\n"
        '          - event: test\n            event_data:\n              value: "{{ math.pi }}"\n'
        "    default:\n"
        '      - event: test\n        event_data:\n          value: "{{ math.pi }}"\n'
        '  - event: test\n    event_data:\n      value: "{{ math.pi }}"\n'
    )
    parsed = yaml_util.parse_yaml(modernize_legacy_blueprint_yaml(content))
    assert isinstance(parsed, dict)
    choose = parsed["actions"][0]
    assert choose["choose"][1]["conditions"] == "{{ pi > 0 }}"
    assert choose["choose"][1]["sequence"][0]["event_data"]["value"] == "{{ pi }}"
    assert choose["default"][0]["event_data"]["value"] == "{{ pi }}"
    assert parsed["actions"][1]["event_data"]["value"] == "{{ math.pi }}"


def test_repeat_count_entry_scope_but_body_loop_carried() -> None:
    """``repeat.count`` sees entry scope; body items see later-iteration writes."""
    content = (
        "action:\n"
        "  - repeat:\n"
        '      count: "{{ math.pi }}"\n'
        "      sequence:\n"
        "        - action: light.turn_on\n"
        "          data:\n"
        '            note: "{{ math.pi }}"\n'
        "        - variables:\n"
        "            math:\n"
        "              pi: 9\n"
    )
    output = modernize_legacy_blueprint_yaml(content)
    # Exactly the count field rewrites; the first body item keeps
    # ``math.pi`` (loop-carried ``variables`` write).
    assert 'count: "{{ pi }}"' in output
    assert 'note: "{{ math.pi }}"' in output
    assert output.count("{{ pi }}") == 1


@pytest.mark.parametrize(
    ("control", "count"),
    [
        ("count: 0", 0),
        ("count: 1", 1),
        ("count: 2", 2),
        ("count: '00'", 0),
        ("count: '01'", 1),
        ("for_each: []", 0),
        ("for_each: [a]", 1),
        ("for_each: [a, b]", 2),
    ],
)
@pytest.mark.parametrize("merged", [False, True])
def test_repeat_count_body_scope(control: str, count: int, merged: bool) -> None:
    """Only a second iteration can see the later assignment at body entry."""
    sequence = (
        "      sequence:\n"
        "        - event: before\n          event_data:\n            note: '{{ math.pi }}'\n"
        "        - variables:\n            math:\n              pi: 9\n"
        "        - event: after\n          event_data:\n            note: '{{ math.pi }}'\n"
    )
    if merged:
        # A directly specified count overrides the opposite merged loop scope.
        inherited = ""
        if control.startswith("count:"):
            inherited = f"        count: {1 if count > 1 else 2}\n"
        sequence = "      <<:\n" + inherited + textwrap.indent(sequence, "  ")
    content = (
        f"actions:\n  - repeat:\n      {control}\n{sequence}"
        "  - event: outside\n    event_data:\n      note: '{{ math.pi }}'\n"
    )
    expected = content.replace("math.pi", "pi", 1) if count <= 1 else content
    if count == 0:
        expected = expected.removesuffix("math.pi }}'\n") + "pi }}'\n"
    assert modernize_legacy_blueprint_yaml(content) == expected


def test_variables_action_preserves_literal_names_only() -> None:
    """Variable declarations are literal but nested payload keys and values render."""
    content = (
        "sequence:\n  - variables:\n"
        '      "answer {{ 2 \\u007c int }}": "{{ 3 | int }}"\n'
        '      payload:\n        "{{ 4 | int }}": value\n'
        "  - event: test\n    event_data:\n"
        '      response_variable: "{{ 5 | int }}"\n'
        "  - stop: done\n"
        '    response_variable: "answer {{ 2 \\u007c int }}"\n'
    )
    assert modernize_legacy_blueprint_yaml(content) == content.replace("| int", "| int(0)")


def test_single_mapping_variables_action_binds_following_actions() -> None:
    """A non-list ``variables:`` action binds following scalars like a list item."""
    content = (
        "action:\n"
        "  - if: '{{ true }}'\n"
        "    then:\n"
        "      variables:\n"
        "        math:\n"
        "          pi: 9\n"
        "  - event: test.event\n"
        "    event_data:\n"
        "      note: '{{ math.pi }}'\n"
    )
    output = modernize_legacy_blueprint_yaml(content)
    assert "{{ math.pi }}" in output

    input_form = content.replace(
        "      variables:\n        math:\n          pi: 9\n",
        "      variables: !input my_vars\n",
    )
    assert "{{ math.pi }}" in modernize_legacy_blueprint_yaml(input_form)

    payload = (
        "action:\n"
        "  - event: test.event\n"
        "    event_data:\n"
        "      variables:\n"
        "        math:\n"
        "          pi: 9\n"
        "  - event: test.event\n"
        "    event_data:\n"
        "      note: '{{ math.pi }}'\n"
    )
    # Payload mappings stay inert data: the later scalar still rewrites.
    assert "{{ pi }}" in modernize_legacy_blueprint_yaml(payload)


def test_variable_initializers_are_payload_and_bind_sequentially() -> None:
    """Only actual variable names shadow math, even inside later initializers."""
    result = modernize_legacy_blueprint_yaml(
        _blueprint_with_actions(
            "  - variables:\n",
            "      payload:\n        variables:\n          math: 9\n",
            "  - variables:\n",
            "      before: '{{ math.pi }}'\n",
            "      math:\n        pi: 5\n",
            "      after: '{{ math.pi }}'\n",
        )
    )
    assert "before: '{{ pi }}'" in result
    assert "after: '{{ math.pi }}'" in result


def test_merged_variable_initializers_follow_loader_order() -> None:
    """A merged binding precedes direct entries even when the merge appears last."""
    result = modernize_legacy_blueprint_yaml(
        _blueprint_with_actions(
            "  - variables:\n",
            "      after: '{{ math . pi }}'\n",
            "      <<:\n        - math:\n            pi: 9\n        - before: '{{ math.pi }}'\n",
        )
    )
    assert "before: '{{ pi }}'" in result
    assert "after: '{{ math . pi }}'" in result


def test_merged_variable_name_is_literal() -> None:
    """A merged declaration still matches its literal response variable."""
    name = r'"answer {{ 2 \u007c int }}"'
    result = modernize_legacy_blueprint_yaml(
        _blueprint_with_actions(
            "  - variables:\n",
            f"      <<:\n        - {name}:\n",
            "            '{{ 3 | int }}': '{{ 4 | int }}'\n",
            f"  - stop: done\n    response_variable: {name}\n",
        )
    )
    assert result.count(name) == 2
    assert "'{{ 3 | int(0) }}': '{{ 4 | int(0) }}'" in result


def test_jinja_string_with_escaped_newline() -> None:
    """A quoted continuation must not hide the remainder of its tag."""
    template = '{{ "a\\\nb" ~ math.pi }}'
    assert _modernize_jinja_expressions(template) == template.replace("math.pi", "pi")


def test_jinja_filter_arg_call_uses_body_frame_for_inner_macro() -> None:
    """A macro defined in the filter body binds filter-arg calls; an outer one does not."""
    env = TemplateEnvironment(None)
    inside = (
        "{% filter replace('a', m()) %}{% macro m() %}{{ math.pi }}{% endmacro %}"
        "{% set math={'pi':'B'} %}a{% endfilter %}"
    )
    assert _modernize_jinja_expressions(inside) == inside
    assert _check_math_module_usages(env.parse(inside), env) == []
    outside = (
        "{% macro m() %}{{ math.pi }}{% endmacro %}"
        "{% filter replace('a', m()) %}{% set math={'pi':'B'} %}a{% endfilter %}"
    )
    assert _modernize_jinja_expressions(outside) == outside.replace("math.pi", "pi")


def test_explicit_yaml_key_token_does_not_block_rename() -> None:
    """An explicit ``? delay`` key is not an emitter rename site and cannot collide."""
    from custom_components.blueprints_updater.blueprint_validation import (
        _yaml_rename_collides,
    )

    explicit = "action:\n  - ? delay\n    : 1\n    alias: 2\n"
    assert _yaml_rename_collides(explicit, {"delay": "alias"}) is False
    ordinary = "action:\n  - delay: 1\n    alias: 2\n"
    assert _yaml_rename_collides(ordinary, {"delay": "alias"}) is True
    # Outside action/trigger sections the projection never applies.
    assert _yaml_rename_collides("other:\n  delay: 1\n  alias: 2\n", {"delay": "alias"}) is False
    # Unparseable content yields no mappings to collide.
    assert _yaml_rename_collides("action: [unclosed\n", {"delay": "alias"}) is False
    content = explicit + "  - service: light.turn_on\n"
    result = modernize_legacy_blueprint_yaml(content, dynamic_replacements={"delay": "alias"})
    assert "action: light.turn_on" in result


def test_jinja_call_block_to_unknown_macro_rewrites() -> None:
    """A call block targeting an unknown macro rewrites like plain body text."""
    template = "{% call m() %}{{ math.pi }}{% endcall %}"
    assert _modernize_jinja_expressions(template) == template.replace("math.pi", "pi")


def test_jinja_bare_caller_and_self_recursive_macro() -> None:
    """Bare ``caller`` references and self-recursive macros keep walker semantics."""
    bare = "{% macro m() %}{{ caller }}{% endmacro %}{% call m() %}x{% endcall %}"
    assert _modernize_jinja_expressions(bare) == bare
    recursive = "{% macro m() %}{{ m() }}{{ math.pi }}{% endmacro %}{{ m() }}"
    assert _modernize_jinja_expressions(recursive) == recursive.replace("math.pi", "pi")


def test_preceding_action_names_tolerates_yaml_alias() -> None:
    """An alias node in an action section binds nothing and breaks nothing."""
    from custom_components.blueprints_updater.blueprint_validation import (
        _scalar_preceding_action_names,
    )

    result = _scalar_preceding_action_names(
        "trigger:\n"
        "  - platform: state\n"
        "    entity_id: &eid light.x\n"
        "  - platform: state\n"
        "    entity_id: *eid\n"
        "    value_template: '{{ math.pi }}'\n"
    )
    assert result


def test_modernize_returns_original_on_constructor_errors() -> None:
    """Constructor-escaped parse errors return the original text unchanged."""
    bool_content = (
        "blueprint:\n  name: T\n  domain: automation\n"
        "action:\n  - service: light.turn_on\n"
        "    data:\n      flag: !!bool maybe\n"
    )
    assert modernize_legacy_blueprint_yaml(bool_content) == bool_content
    timestamp_content = bool_content.replace("!!bool maybe", "!!timestamp foo")
    assert modernize_legacy_blueprint_yaml(timestamp_content) == timestamp_content


def test_filter_exception_restores_frame_stacks(monkeypatch) -> None:
    """A failed filter argument visit pops the frame kept by the body."""
    from jinja2 import nodes as jinja_nodes

    from custom_components.blueprints_updater.blueprint_validation import (
        _TemplateScope,
        _TemplateScopeWalker,
    )

    env = TemplateEnvironment(None)
    walker = _TemplateScopeWalker(env)
    block = env.parse("{% filter upper %}x{% endfilter %}").body[0]
    assert isinstance(block, jinja_nodes.FilterBlock)
    depths_before = (
        len(walker._frame_stack),
        len(walker._lexical_scopes),
        len(walker._frame_may_stack),
    )

    visit = walker._visit

    def _raising_visit(node, scope):
        """Fail only once the successfully visited body has kept its frame."""
        if node is block.filter:
            assert len(walker._frame_stack) == depths_before[0] + 1
            raise RuntimeError("boom")
        return visit(node, scope)

    monkeypatch.setattr(walker, "_visit", _raising_visit)
    with pytest.raises(RuntimeError, match="boom"):
        walker._visit_filter_and_body(block.filter, block.body, _TemplateScope(set(), set()))

    assert (
        len(walker._frame_stack),
        len(walker._lexical_scopes),
        len(walker._frame_may_stack),
    ) == depths_before

    # On a shared (unpushed) frame the except path pops only the may stack.
    def _raising_body_visit(_node, _scope):
        """Fail during the body, before returning the frame."""
        raise RuntimeError("boom")

    monkeypatch.setattr(walker, "_visit", _raising_body_visit)
    walker._frame_stack.append((999, set()))
    enclosing_scope = _TemplateScope(set(), set())
    walker._lexical_scopes.append(enclosing_scope)
    with pytest.raises(RuntimeError, match="boom"):
        walker._visit_statements(
            block.body, _TemplateScope(set(), set()), new_frame=False, keep_frame=True
        )
    assert len(walker._frame_stack) == 1
    assert len(walker._lexical_scopes) == 1
    assert walker._lexical_scopes[0] is enclosing_scope
    assert walker._frame_may_stack == []


def test_jinja_diamond_macro_calls_resolve_without_blowup(monkeypatch) -> None:
    """Converging call paths resolve each call node once, not per distinct path."""
    from custom_components.blueprints_updater.blueprint_validation import (
        _TemplateScopeWalker,
    )

    levels = 12
    parts: list[str] = []
    call_nodes = 0
    for index in range(levels):
        for prefix in ("a", "b"):
            if index + 1 < levels:
                parts.append(
                    f"{{% macro {prefix}{index}() %}}"
                    f"{{{{ a{index + 1}() }}}}{{{{ b{index + 1}() }}}}"
                    "{% endmacro %}"
                )
                call_nodes += 2
            else:
                parts.append(f"{{% macro {prefix}{index}() %}}{{{{ math.pi }}}}{{% endmacro %}}")
    parts.append("{{ a0() }}{{ b0() }}")
    call_nodes += 2
    resolutions = {"count": 0}
    real_uncached = _TemplateScopeWalker._resolve_call_frame_maps_uncached
    dependency_walks = set()
    real_checked = _TemplateScopeWalker._call_checked_macro_ids

    def counting_uncached(self, call, visiting=frozenset()):
        """Count uncached frame resolutions performed by the walker."""
        resolutions["count"] += 1
        return real_uncached(self, call, visiting)

    def checking_dependencies(self, call):
        """Require the transitive dependencies of any call to be walked at most once."""
        assert id(call) not in dependency_walks
        dependency_walks.add(id(call))
        return real_checked(self, call)

    monkeypatch.setattr(
        _TemplateScopeWalker, "_resolve_call_frame_maps_uncached", counting_uncached
    )
    monkeypatch.setattr(_TemplateScopeWalker, "_call_checked_macro_ids", checking_dependencies)
    output = _modernize_jinja_expressions("".join(parts))
    assert "{{ pi }}" in output
    assert resolutions["count"] <= call_nodes


def test_macro_default_error_only_counts_calls_omitting_that_parameter() -> None:
    """Default diagnostics are judged by calls that evaluate the default."""
    env = TemplateEnvironment(None)
    safe_omit = (
        "{% macro m(p=math.pi) %}{{ p }}{% endmacro %}{{ m(p=3) }}{% set math={'pi': 1} %}{{ m() }}"
    )
    # The only default-evaluating call runs after ``math`` is bound; the
    # supplying call before any binding must not keep the diagnostic.
    assert _check_math_module_usages(env.parse(safe_omit), env) == []
    assert _modernize_jinja_expressions(safe_omit) == safe_omit
    independent_use = safe_omit.replace("{{ m(p=3) }}", "{{ m(p=3) }}{{ math }}")
    assert len(_check_math_module_usages(env.parse(independent_use), env)) == 1

    bad_omit = (
        "{% macro m(p=math.pi) %}{{ p }}{% endmacro %}{{ m() }}{% set math={'pi': 1} %}{{ m(p=3) }}"
    )
    # A supplying call after the binding cannot rescue the omitting
    # call that evaluates the default without ``math``.
    assert _check_math_module_usages(env.parse(bad_omit), env) != []

    supplying_only = "{% macro m(p=math.pi) %}{{ p }}{% endmacro %}{{ m(p=3) }}"
    assert _check_math_module_usages(env.parse(supplying_only), env) == []


def test_jinja_starred_arguments_keep_source_order() -> None:
    """Keyword arguments on both sides of a star align with their AST sites."""
    template = "{{ f(a=math.pi, *[math.e], b=math.tau) }}"
    assert _modernize_jinja_expressions(template) == "{{ f(a=pi, *[e], b=tau) }}"


def test_jinja_filter_args_keep_conditional_local_binding() -> None:
    """A later outer binding cannot hide a local filter-body assignment."""
    template = (
        "{% macro m() %}{% filter replace('a', math.pi) %}"
        "{% if cond %}{% set math={'pi': 1} %}{% endif %}a{% endfilter %}{% endmacro %}"
        "{{ m() }}{% set math={'pi': 2} %}"
    )
    assert _modernize_jinja_expressions(template) == template
    no_local = template.replace("{% if cond %}{% set math={'pi': 1} %}{% endif %}", "")
    assert _modernize_jinja_expressions(no_local) == no_local.replace("math.pi", "pi")


def test_parallel_shorthand_target_first_keeps_both_sequences() -> None:
    """Wrapping a target-first action must keep both shorthand sequence levels."""
    source = (
        "blueprint:\n  name: T\n  domain: automation\n"
        "action:\n"
        "  - parallel:\n"
        "      - - entity_id: light.test\n"
        "          service: light.turn_on\n"
    )
    result = yaml_util.parse_yaml(modernize_legacy_blueprint_yaml(source))
    assert isinstance(result, dict)
    assert result["action"] == [
        {"parallel": [[{"action": "light.turn_on", "target": {"entity_id": "light.test"}}]]}
    ]


def test_macro_default_attribute_shadowed_by_any_parameter() -> None:
    """A parameter named like the attribute blocks ``math.<attr>`` rewrites."""
    own = "{% macro m(pi=math.pi) %}{{ pi }}{% endmacro %}{{ m() }}"
    assert _modernize_jinja_expressions(own) == own
    later = "{% macro m(x=math.pi, pi=0) %}{{ x }}{% endmacro %}{{ m() }}"
    assert _modernize_jinja_expressions(later) == later
    plain = "{% macro m(x=math.pi) %}{{ x }}{% endmacro %}{{ m() }}"
    assert _modernize_jinja_expressions(plain) == plain.replace("math.pi", "pi")


def test_callback_default_attribute_shadowed_by_later_parameter() -> None:
    """A callback default resolves later parameters before global names."""
    text = (
        "{% macro m() %}{{ caller() }}{% endmacro %}"
        "{% call(x=(math).pi, pi=9) m() %}{{ x }}{% endcall %}"
    )
    assert _modernize_jinja_expressions(text) == text
    plain = text.replace(", pi=9", "")
    assert _modernize_jinja_expressions(plain) == plain.replace("(math).pi", "pi")


def test_executable_input_sequence_blocks_following_rewrites() -> None:
    """``!input`` in executable sequence positions binds unknown names."""
    sequence_item = (
        "action:\n"
        "  - !input my_action\n"
        "  - action: light.turn_on\n"
        "    data:\n"
        '      note: "{{ math.pi }}"\n'
    )
    assert "{{ math.pi }}" in modernize_legacy_blueprint_yaml(sequence_item)

    sequence_field = (
        "action:\n"
        "  - repeat:\n"
        "      until:\n"
        "        - condition: template\n"
        '          value_template: "{{ math.pi }}"\n'
        "      sequence: !input steps\n"
        "  - action: light.turn_on\n"
        "    data:\n"
        '      note: "{{ math.pi }}"\n'
    )
    output = modernize_legacy_blueprint_yaml(sequence_field)
    assert "{{ pi }}" not in output

    payload_control = (
        "action:\n"
        "  - action: light.turn_on\n"
        "    data:\n"
        "      items: !input things\n"
        '      note: "{{ math.pi }}"\n'
    )
    # Inert payload ``!input`` binds nothing: the rewrite still applies.
    assert 'note: "{{ pi }}"' in modernize_legacy_blueprint_yaml(payload_control)


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("bound", [False, True])
def test_trigger_variables_seed_actions_without_cross_trigger_leak(
    nested: bool, bound: bool
) -> None:
    """Trigger variables seed actions; sibling triggers stay isolated."""
    triggers = (
        "  - platform: state\n"
        "    entity_id: light.example\n"
        "    variables:\n"
        "      math: 9\n"
        "  - platform: template\n"
        '    value_template: "{{ math.pi }}"\n'
    )
    if not bound:
        triggers = triggers.replace("    variables:\n      math: 9\n", "")
    if nested:
        triggers = "  - triggers:\n" + textwrap.indent(triggers, "    ")
    content = (
        f"blueprint:\n  name: T\ntriggers:\n{triggers}"
        "action:\n"
        "  - action: light.turn_on\n"
        "    data:\n"
        '      note: "{{ math.pi }}"\n'
    )
    output = modernize_legacy_blueprint_yaml(content)
    # Second trigger rewrites (no leak from the first); action keeps
    # the trigger-provided ``math`` binding.
    assert 'value_template: "{{ pi }}"' in output
    assert ('note: "{{ math.pi }}"' if bound else 'note: "{{ pi }}"') in output


def test_event_data_template_variables_do_not_bind_later_actions() -> None:
    """An event payload named variables does not assign script variables."""
    content = (
        "actions:\n"
        "  - event: example\n"
        "    event_data_template:\n"
        "      variables:\n"
        "        math: 9\n"
        "  - event: example\n"
        '    event_data:\n      note: "{{ math.pi }}"\n'
    )
    assert 'note: "{{ pi }}"' in modernize_legacy_blueprint_yaml(content)


def test_unknown_inserted_trigger_bindings_preserve_action_reference() -> None:
    """Both nested trigger lists and wait triggers can be supplied by a blueprint input."""
    action = "  - action: light.turn_on\n    data:\n      note: '{{ math.pi }}'\n"
    explicit_trigger = "\n      - trigger: event\n        event_type: example\n"
    for root, nested in (
        ("triggers:\n  - triggers:", "\nactions:\n"),
        ("actions:\n  - wait_for_trigger:", "\n"),
    ):
        unknown = root + " !input inserted" + nested + action
        assert "{{ math.pi }}" in modernize_legacy_blueprint_yaml(unknown)
        explicit = root + explicit_trigger + nested + action
        assert "{{ pi }}" in modernize_legacy_blueprint_yaml(explicit)


def test_caller_variables_can_shadow_math() -> None:
    """Script callers and automation.trigger can both supply math at run time."""
    script = (
        "blueprint:\n  name: T\n  domain: script\n"
        "sequence:\n  - service: light.turn_on\n    data:\n      note: '{{ math.pi }}'\n"
    )
    rewritten = modernize_legacy_blueprint_yaml(script)
    assert "action: light.turn_on" in rewritten
    assert "{{ math.pi }}" in rewritten
    implicit = script.replace("  domain: script\n", "").replace("math.pi", "math . pi")
    assert "{{ math . pi }}" in modernize_legacy_blueprint_yaml(implicit, FunctionalDomain.SCRIPT)
    automation = script.replace("domain: script", "domain: automation").replace(
        "sequence:", "actions:"
    )
    automation = automation.replace("{{ math.pi }}", "{{ math.pi }} {{ value | int }}")
    assert "{{ math.pi }} {{ value | int(0) }}" in modernize_legacy_blueprint_yaml(automation)
    assert "{{ math . pi }}" in modernize_legacy_blueprint_yaml(
        implicit.replace("sequence:", "actions:"), FunctionalDomain.AUTOMATION
    )


def test_single_mapping_input_service_targets_wrap() -> None:
    """A single-action mapping with ``!input`` service wraps target siblings."""
    content = (
        "blueprint:\n  name: T\n  domain: automation\n"
        "action:\n"
        "  service: !input svc\n"
        "  entity_id: light.x\n"
    )
    output = modernize_legacy_blueprint_yaml(content)
    assert "target:\n    entity_id: light.x" in output

    root_input = "blueprint:\n  name: T\n  domain: automation\naction: !input acts\n"
    assert modernize_legacy_blueprint_yaml(root_input) == root_input


def test_deeply_nested_yaml_modernization_returns_original(monkeypatch) -> None:
    """A document too deep to compose is left unchanged, not an exception."""
    from custom_components.blueprints_updater.blueprint_validation import (
        _document_level_variable_names,
        _modernize_yaml_scalar_values,
    )

    deep = _blueprint_with_actions(
        "  - event: test.event\n    event_data:\n      note: '{{ math.pi }}'\n"
    )
    assert "{{ pi }}" in modernize_legacy_blueprint_yaml(deep)
    assert "{{ pi }}" in _modernize_yaml_scalar_values(deep)

    def recursion_limit(*_args, **_kwargs):
        """Force the parser's recursion-limit fallback."""
        raise RecursionError

    monkeypatch.setattr(yaml, "compose", recursion_limit)
    assert modernize_legacy_blueprint_yaml(deep) == deep
    # The scalar-pass helpers fail closed on their own as well.
    assert _modernize_yaml_scalar_values(deep) == deep
    assert _document_level_variable_names(deep) == {}


def test_tagged_input_sequence_and_trigger_seed_unknown_bindings() -> None:
    """Tagged executable sequences and ``trigger: !input`` seed unknown names."""
    tagged_sequence = (
        "blueprint:\n  name: T\n"
        "action:\n"
        "  - if: '{{ true }}'\n"
        "    then: !input steps\n"
        "  - event: test.event\n    event_data:\n      note: '{{ math.pi }}'\n"
    )
    # ``then: !input`` is a scalar in an executable position.
    assert "{{ math.pi }}" in modernize_legacy_blueprint_yaml(tagged_sequence)
    assert "{{ pi }}" in modernize_legacy_blueprint_yaml(
        tagged_sequence.replace("!input steps", "[]")
    )

    trigger_input = (
        "blueprint:\n  name: T\n"
        "trigger: !input triggers\n"
        "action:\n"
        "  - action: light.turn_on\n"
        "    data:\n"
        '      note: "{{ math.pi }}"\n'
    )
    assert 'note: "{{ math.pi }}"' in modernize_legacy_blueprint_yaml(trigger_input)
    assert "{{ pi }}" in modernize_legacy_blueprint_yaml(
        trigger_input.replace("!input triggers", "[]")
    )


def test_modernize_root_non_scalar_key_skipped() -> None:
    """A non-scalar root key does not break the preceding-names pass."""
    from custom_components.blueprints_updater.blueprint_validation import (
        _scalar_preceding_action_names,
    )

    content = (
        "? [complex, key]\n"
        ": value\n"
        "action:\n"
        "  - variables:\n"
        "      math: 9\n"
        "  - stop: '{{ math.pi }}'\n"
    )
    result = _scalar_preceding_action_names(content)
    assert result  # action scalars were still collected past the odd key


def _blueprint_with_actions(*action_lines: str) -> str:
    """Isolate action scope without a caller-supplied run-variable environment."""
    return "trigger:\n  - trigger: time\n    at: '10:00:00'\naction:\n" + "".join(action_lines)


def test_input_service_name_does_not_block_modernization() -> None:
    """A scalar ``service: !input`` name cannot bind variables downstream."""
    result = modernize_legacy_blueprint_yaml(
        _blueprint_with_actions(
            "  - service: !input svc\n",
            "  - event: test.event\n    event_data:\n      note: '{{ math.pi }}'\n",
        )
    )
    assert "{{ pi }}" in result
    assert "math.pi" not in result


@pytest.mark.parametrize("block_key", ["choose", "repeat"])
def test_input_choose_repeat_blocks_modernization(block_key: str) -> None:
    """Instance-supplied choose/repeat blocks may bind ``math`` downstream."""
    result = modernize_legacy_blueprint_yaml(
        _blueprint_with_actions(
            f"  - {block_key}: !input supplied_actions\n",
            "  - event: test.event\n    event_data:\n      note: '{{ math.pi }}'\n",
        )
    )
    assert "{{ math.pi }}" in result


def test_parenthesised_math_receiver_modernizes() -> None:
    """``(math).pi`` aligns with the AST site and rewrites to ``pi``."""
    assert _modernize_jinja_expressions("{{ (math).pi }}") == "{{ pi }}"
    assert _modernize_jinja_expressions("{{ (math).pi + math.pi }}") == "{{ pi + pi }}"
    assert _modernize_jinja_expressions("{{ f (math).pi + math.pi }}") == "{{ f (math).pi + pi }}"
    local = '{% with math={"pi": 9} %}{{ ((math)).pi }}{% endwith %}'
    assert _modernize_jinja_expressions(local + "{{ math.pi }}") == local + "{{ pi }}"
    nested = "{{ f((math)).pi + ((math)).pi }}"
    assert _modernize_jinja_expressions(nested) == "{{ f((math)).pi + pi }}"
    assert (
        _modernize_jinja_expressions("{{ not(math).pi if false else foo·math.pi }}")
        == "{{ not(pi) if false else foo·math.pi }}"
    )
    assert _modernize_jinja_expressions("{{ (-math).pi + math.pi }}") == "{{ (-math).pi + pi }}"
    assert _modernize_jinja_expressions("{{ (math).floor(1.5) }}") == (
        _modernize_jinja_expressions("{{ math.floor(1.5) }}")
    )
    assert (
        _modernize_jinja_expressions(
            "{{ f((math)).floor(3) + ((math)).floor(1.5) + math.ceil(2.5) }}"
        )
        == '{{ f((math)).floor(3) + ((1.5) | round(0, "floor")) + ((2.5) | round(0, "ceil")) }}'
    )
    assert _modernize_jinja_expressions("{{ (math).floor(9007199254740993) }}") == (
        "{{ (9007199254740993) }}"
    )
    with pytest.raises(ValueError, match="preserves this operand"):
        _modernize_jinja_expressions("{{ (math).floor(x) }}")


@pytest.mark.parametrize("timeout", ["0", "'00:00:00'", "\n      seconds: 0", "1", "'{{ delay }}'"])
def test_wait_trigger_timeout_scope(timeout: str) -> None:
    """Only waits that can attach triggers may export trigger variables."""
    result = modernize_legacy_blueprint_yaml(
        _blueprint_with_actions(
            "  - wait_for_trigger:\n"
            "      - trigger: event\n"
            "        event_type: example\n"
            "        variables:\n          math:\n            pi: 9\n"
            f"    timeout: {timeout}\n    continue_on_timeout: true\n",
            "  - event: test.event\n    event_data:\n      note: '{{ math.pi }}'\n",
        )
    )
    assert ("{{ math.pi }}" if timeout in ("1", "'{{ delay }}'") else "{{ pi }}") in result


def test_wait_trigger_siblings_share_only_the_entry_scope() -> None:
    """A trigger's output variables bind after the wait, not while attaching siblings."""
    result = modernize_legacy_blueprint_yaml(
        _blueprint_with_actions(
            "  - wait_for_trigger:\n"
            "      - trigger: event\n"
            "        event_type: example\n"
            "        variables:\n"
            "          math:\n"
            "            pi: 9\n"
            "      - trigger: template\n"
            "        value_template: '{{ math.pi > 0 }}'\n",
            "  - event: test.event\n    event_data:\n      note: '{{ math.pi }}'\n",
        )
    )
    assert "{{ pi > 0 }}" in result
    assert "{{ math.pi }}" in result


@pytest.mark.parametrize(
    "merge",
    [
        "      entity_id: light.other",
        "      - alias: Desk\n      - <<:\n          entity_id: light.other",
    ],
)
async def test_service_wrap_preserves_explicit_entity_override(
    hass: HomeAssistant, merge: str
) -> None:
    """Moving the override under target would expose the inherited entity."""
    content = _blueprint_with_actions(
        f"  - entity_id: light.desk\n    service: light.turn_on\n    <<:\n{merge}\n"
    )
    original = yaml_util.parse_yaml(content)
    modernized = yaml_util.parse_yaml(modernize_legacy_blueprint_yaml(content))
    assert isinstance(original, dict)
    assert isinstance(modernized, dict)
    assert modernized["action"][0]["action"] == "light.turn_on"
    before = service.async_prepare_call_from_config(hass, cv.SCRIPT_SCHEMA(original["action"])[0])
    after = service.async_prepare_call_from_config(hass, cv.SCRIPT_SCHEMA(modernized["action"])[0])
    assert before["target"] == {"entity_id": ["light.desk"]}
    assert after == before


def test_trigger_attribute_and_context_id_rendering() -> None:
    """State attributes and trigger IDs are literal, but event context IDs render."""
    content = (
        "triggers:\n"
        "  - trigger: state\n    entity_id: sensor.example\n    attribute: '{{ math.pi }}'\n"
        "  - trigger: event\n    event_type: example\n    id: '{{ math.pi }}'\n"
        "    context:\n      id: '{{ math . pi }}'\n"
    )
    assert modernize_legacy_blueprint_yaml(content) == content.replace("math . pi", "pi")


@pytest.mark.parametrize("merged_target", [True, False])
def test_service_wrap_respects_merged_target(merged_target: bool) -> None:
    """Wrapping a preceding entity must not shadow a target supplied by a merge."""
    inherited = "target:\n        area_id: kitchen" if merged_target else "alias: Lamp"
    content = _blueprint_with_actions(
        "  - entity_id: light.desk\n    service: light.turn_on\n    <<:\n      " + inherited + "\n"
    )
    action = yaml.safe_load(modernize_legacy_blueprint_yaml(content))["action"][0]
    assert action["action"] == "light.turn_on"
    if merged_target:
        assert action["target"] == {"area_id": "kitchen"}
        assert action["entity_id"] == "light.desk"
    else:
        assert action["target"] == {"entity_id": "light.desk"}


@pytest.mark.parametrize("condition", ["state", "!input kind"])
@pytest.mark.parametrize("state", ["'prefix {{ math . pi }}'", "['off', '{{ math . pi }}']"])
def test_state_condition_compares_literal_strings(condition: str, state: str) -> None:
    """Only the event payload renders its state field."""
    content = _blueprint_with_actions(
        f"  - if:\n      - condition: {condition}\n        entity_id: sensor.test\n"
        '        attribute: "key \\u007b\\u007b 5 | int }}"\n'
        f"        state: {state}\n"
        "    then:\n      - event: test\n        event_data:\n          state: '{{ math.pi }}'\n"
    )
    assert modernize_legacy_blueprint_yaml(content) == content.replace("math.pi", "pi")


def test_numeric_defaults_preserve_dotted_filters() -> None:
    """A dotted filter must not invalidate other edits in the decoded scalar."""
    from custom_components.blueprints_updater.blueprint_validation import (
        _modernize_yaml_scalar_values,
    )

    env = TemplateEnvironment(None)
    env.filters["int.custom"] = str
    content = _blueprint_with_actions(
        "  - event: test\n    event_data:\n"
        '      note: "{{ 2 \\u007c int.custom }} {{ v | float }} {{ v | int }}"\n'
    )
    parsed = yaml.safe_load(_modernize_yaml_scalar_values(content, env=env))
    note = parsed["action"][0]["event_data"]["note"]
    assert note == "{{ 2 | int.custom }} {{ v | float(0) }} {{ v | int(0) }}"
    assert env.from_string(note).render(v="3") == "2 3.0 3"


def test_numeric_defaults_respect_overrides() -> None:
    """A unary override is valid without an extra default argument."""
    env = TemplateEnvironment(None)
    env.filters["int"] = lambda value: 17
    source = "{{ v | int }} {{ v | float }}"
    rewritten = _modernize_jinja_expressions(source, env=env)
    assert rewritten == "{{ v | int }} {{ v | float(0) }}"
    assert env.from_string(rewritten).render(v="2") == "17 2.0"


def test_state_condition_validation_skips_literal_comparisons(coordinator) -> None:
    """Root and nested state comparisons are literal, unlike event payloads."""
    check = coordinator._validate_template_value
    condition = {"condition": "state", "state": "{{ example", "attribute": "{{ attr"}
    assert check({"conditions": [condition]}, "") is None
    assert check({"action": [{"if": [condition]}]}, "") is None
    assert check({"action": [{"event_data": condition}]}, "") is not None


def test_standalone_explicit_target_key_does_not_revert_service_rename() -> None:
    """Keep the explicit entry intact when its indicator owns a separate line."""
    content = _blueprint_with_actions(
        "  - service: light.turn_on\n    ?\n      entity_id\n    : light.x\n",
    )
    modernized = modernize_legacy_blueprint_yaml(content)
    assert "action: light.turn_on" in modernized
    assert yaml.safe_load(modernized)["action"][0]["entity_id"] == "light.x"


def test_script_unknown_math_bindings_allow_numeric_filter_defaults() -> None:
    """Script caller variables can shadow math, but cannot shadow a Jinja filter."""
    content = (
        "blueprint:\n  name: Script\n  domain: script\n"
        "sequence:\n  - action: light.turn_on\n"
        '    data:\n      note: "{{ math.pi }} {{ value | int }}"\n'
    )
    assert "{{ math.pi }} {{ value | int(0) }}" in modernize_legacy_blueprint_yaml(content)


@pytest.mark.parametrize("binding_section", ["variables", "trigger_variables"])
def test_template_trigger_uses_attach_time_bindings(binding_section: str) -> None:
    """Run-time automation variables cannot shadow math in a template trigger."""
    content = (
        "blueprint:\n  name: T\n  domain: automation\n"
        f"{binding_section}:\n  math: {{pi: 4}}\n"
        "triggers:\n  - trigger: template\n"
        '    value_template: "{{ math.pi > 3 }}"\n'
        "actions:\n  - event: test.event\n    event_data:\n"
        '      note: "{{ math.pi }}"\n'
    )
    result = modernize_legacy_blueprint_yaml(content)
    expected = "pi" if binding_section == "variables" else "math.pi"
    assert f"{{{{ {expected} > 3 }}}}" in result
    assert "{{ math.pi }}" in result


def test_extends_tag_does_not_break_modernization() -> None:
    """An ``{% extends %}`` tag occupies a site so later tags still align."""
    assert (
        _modernize_jinja_expressions("{% extends 'base' %}{{ math.pi }}")
        == "{% extends 'base' %}{{ pi }}"
    )


def test_lone_surrogate_scalar_does_not_revert_sibling_rewrites() -> None:
    """Escaped lone surrogates round-trip without discarding clean rewrites."""
    result = modernize_legacy_blueprint_yaml(
        _blueprint_with_actions(
            "  - variables:\n",
            '      bad: "\\ud800 {{ math.pi }}"\n',
            '      clean: "{{ math.pi }}"\n',
        )
    )
    assert '"\\ud800 {{ pi }}"' in result
    assert 'clean: "{{ pi }}"' in result


def test_yaml_duplicate_keys_detected_after_alias() -> None:
    """Duplicate keys after an alias value remain detectable."""
    assert _yaml_has_duplicate_keys("a: &v 1\nb: *v\nc: 1\nc: 2\n") is True
    assert _yaml_has_duplicate_keys("a: &v 1\nb: *v\nc: 1\nd: 2\n") is False
    assert _yaml_has_duplicate_keys("&k key: 1\n*k : 2\n") is True
