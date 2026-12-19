"""Console choice fields preserve labels, defaults, and JSON values."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

NODE = shutil.which("node")
CONSOLE = Path(__file__).resolve().parents[2] / "src/aiohttp_tiny_mcp/console/console.js"
pytestmark = [pytest.mark.skipif(NODE is None, reason="node is not installed")]

# Model the DOM operations used by form fields, including select defaults.
DOM = """
function element(tag, className, text) {
  return {
    tag, tagName: tag.toUpperCase(), className, text, dataset: {}, children: [],
    checked: false, _value: undefined,
    validity: {badInput: false},
    get valueAsNumber() { return this.value === "" ? NaN : Number(this.value); },
    listeners: {},
    addEventListener(name, callback) { this.listeners[name] = callback; },
    get options() { return this.children; },
    setAttribute(name, value) { this[name] = value; },
    append(...children) { this.children.push(...children); },
    set value(value) { this._value = String(value); },
    get value() {
      if (this.tag === "select") {
        if (this._value === undefined) return this.children[0]?.value || "";
        return this.children.some(child => child.value === this._value) ? this._value : "";
      }
      return this._value ?? (this.tag === "option" ? this.text : "");
    }
  };
}
"""


def render(property, *, required=False, selected=None, null_states=(), checked_choices=None):
    source = CONSOLE.read_text()
    functions = source[source.index("function buildFields(") : source.index("function show(")]
    driver = (
        DOM
        + functions
        + f"""
const into = element("div");
const fields = buildFields({{
  properties: {{value: {json.dumps(property)}}},
  required: {json.dumps(["value"] if required else [])}
}}, into);
const input = fields[0];
const selected = {json.dumps(selected)};
if (selected !== null) input.value = input.children[selected].value;
const checkedChoices = {json.dumps(checked_choices)};
if (checkedChoices !== null) input.choiceInputs.forEach((option, index) => {{
  option.checked = checkedChoices.includes(index);
}});
for (const checked of {json.dumps(null_states)}) {{
  input.nullToggle.checked = checked;
  input.nullToggle.onchange();
}}
process.stdout.write(JSON.stringify({{
  disabled: input.disabled || false,
  nullable: !!input.nullToggle,
  heading: into.children[0].children[0].className,
  tag: input.tag,
  step: input.step,
  min: input.min,
  max: input.max,
  labels: input.children.map(child => child.text),
  values: readFields(fields),
  missing: missing(fields).length,
  rowClass: into.children[0].className
}}));
"""
    )
    result = subprocess.run(
        [NODE, "-e", driver], capture_output=True, text=True, check=True, timeout=10
    )
    return json.loads(result.stdout)


def test_multiline_strings_preserve_whitespace():
    text = "  first line\n    second line\n"
    schema = {"type": "string", "default": text, "x-multiline": True}
    field = render(schema, required=True)
    assert field["tag"] == "textarea"
    assert field["values"] == {"value": text}
    assert render({**schema, "default": ""}, required=True)["missing"] == 1
    assert render({**schema, "x-multiline": False})["tag"] == "input"

    nullable = {"anyOf": [schema, {"type": "null"}], "default": text}
    assert render(nullable, null_states=[True])["values"] == {"value": None}
    restored = render(nullable, null_states=[True, False])
    assert restored["tag"] == "textarea"
    assert restored["values"] == {"value": text}


def test_named_oneof_choices_and_default():
    result = render(
        {
            "oneOf": [{"const": "a", "title": "Alpha"}, {"const": "b", "title": "Beta"}],
            "default": "b",
        },
        required=True,
    )
    assert result["tag"] == "select"
    assert result["labels"] == ["Alpha", "Beta"]
    assert result["values"] == {"value": "b"}
    assert result["missing"] == 0


@pytest.mark.parametrize("value", ["", "  spaced  ", 0, 1.5, False, True, None, [1], {"a": 1}])
def test_oneof_preserves_json_values(value):
    result = render({"oneOf": [{"const": value}]}, required=True)
    assert result["values"] == {"value": value}
    assert result["missing"] == 0


def test_optional_choice_can_be_omitted_or_selected():
    schema = {"type": "boolean", "oneOf": [{"enum": [False], "title": "No"}]}
    assert render(schema)["values"] == {}
    result = render(schema, selected=1)
    assert result["values"] == {"value": False}
    assert result["rowClass"] == "argument"
    assert result["labels"] == ["", "No"]


@pytest.mark.parametrize("value", [False, 0, "", None, "0"])
def test_enum_uses_typed_choices(value):
    result = render({"enum": ["other", value], "default": value}, required=True)
    assert result["tag"] == "select"
    assert result["values"] == {"value": value}


def test_select_change_preserves_type():
    result = render({"oneOf": [{"const": 1}, {"const": "1"}]}, required=True, selected=1)
    assert result["values"] == {"value": "1"}


@pytest.mark.parametrize(
    "branches", [[], [{"type": "string"}], [{"const": "a"}, {"type": "string"}]]
)
def test_nonconstant_oneof_keeps_existing_input(branches):
    assert render({"oneOf": branches})["tag"] == "input"


@pytest.mark.parametrize(
    "kind,default",
    [("string", "text"), ("integer", 3), ("boolean", False), ("array", [1]), ("object", {"a": 1})],
)
@pytest.mark.parametrize("style", ["type", "anyOf", "oneOf"])
def test_nullable_toggle_disables_and_restores_value(kind, default, style):
    schema = (
        {"type": [kind, "null"]} if style == "type" else {style: [{"type": kind}, {"type": "null"}]}
    )
    schema["default"] = default
    checked = render(schema, required=True, null_states=[True])
    assert checked["values"] == {"value": None}
    assert checked["disabled"] is True
    assert checked["missing"] == 0
    assert checked["heading"] == "argument-heading"
    restored = render(schema, required=True, null_states=[True, False])
    assert restored["values"] == {"value": default}
    assert restored["disabled"] is False


def test_nullable_array_default_and_absence():
    schema = {
        "anyOf": [{"type": "array", "items": {"type": "string"}}, {"type": "null"}],
        "default": None,
    }
    assert render(schema)["values"] == {"value": None}
    assert render(schema)["disabled"] is True
    assert render(schema, null_states=[False])["values"] == {}
    assert render(schema, required=True, null_states=[False])["missing"] == 1


def test_nullable_enum_and_named_choices():
    for branch in [
        {"type": "string", "enum": ["a", "b"]},
        {"oneOf": [{"const": "a", "title": "Alpha"}, {"const": "b", "title": "Beta"}]},
    ]:
        schema = {"anyOf": [branch, {"type": "null"}], "default": None}
        assert render(schema)["tag"] == "select"
        assert render(schema)["values"] == {"value": None}
        assert render(schema, selected=2, null_states=[False])["values"] == {"value": "b"}


def test_oneof_null_type_and_constants():
    schema = {"oneOf": [{"const": "a", "title": "Alpha"}, {"type": "null"}]}
    assert render(schema, required=True)["tag"] == "select"
    assert render(schema, required=True)["values"] == {"value": "a"}
    assert render(schema, null_states=[True])["values"] == {"value": None}


def test_nonnullable_field_has_no_toggle():
    assert render({"type": "string"})["nullable"] is False


@pytest.mark.parametrize(
    "items",
    [
        {"enum": ["tasks", "comments", "memory"]},
        {
            "oneOf": [
                {"const": "tasks", "title": "Tasks"},
                {"const": "comments"},
                {"const": "memory"},
            ]
        },
    ],
)
def test_array_choices_defaults_changes_and_empty(items):
    schema = {"type": "array", "items": items, "default": ["tasks", "memory"]}
    assert render(schema)["tag"] == "fieldset"
    assert render(schema)["values"] == {"value": ["tasks", "memory"]}
    assert render(schema, checked_choices=[1])["values"] == {"value": ["comments"]}
    assert render(schema, required=True, checked_choices=[])["values"] == {"value": []}


def test_nullable_array_choices_restore_and_types():
    schema = {
        "anyOf": [{"type": "array", "items": {"enum": [0, False, "", None]}}, {"type": "null"}],
        "default": None,
    }
    assert render(schema)["values"] == {"value": None}
    result = render(schema, checked_choices=[0, 1, 2, 3], null_states=[False, True, False])
    assert result["values"] == {"value": [0, False, "", None]}
    assert result["disabled"] is False


def test_simplified_nullable_schema_uses_null_default():
    result = render({"type": "array", "items": {"enum": ["todo", "done"]}, "default": None})
    assert result["tag"] == "fieldset"
    assert result["nullable"] is True
    assert result["disabled"] is True
    assert result["values"] == {"value": None}


@pytest.mark.parametrize("kind,step,value", [("number", "any", 0.26), ("integer", "1", 1)])
def test_numeric_step_and_bounds(kind, step, value):
    for schema in [
        {"type": kind, "minimum": -1, "maximum": 1},
        {"anyOf": [{"type": kind, "minimum": -1, "maximum": 1}, {"type": "null"}]},
    ]:
        schema["default"] = value
        result = render(schema)
        assert result["step"] == step
        assert result["min"] == -1
        assert result["max"] == 1
        assert result["values"] == {"value": value}


@pytest.mark.parametrize("broken_storage", [False, True])
def test_form_drafts_restore_raw_values_and_null_state(broken_storage):
    source = CONSOLE.read_text()
    functions = source[source.index("function buildFields(") : source.index("function show(")]
    driver = (
        DOM
        + functions
        + f"""
const location = {{pathname: "/console"}};
const endpointUrl = {{href: "http://localhost/mcp?project=a"}};
const data = new Map();
const localStorage = {{
  getItem(key) {{
    if ({json.dumps(broken_storage)}) throw Error("blocked");
    return data.get(key) || null;
  }},
  setItem(key, value) {{
    if ({json.dumps(broken_storage)}) throw Error("full");
    data.set(key, value);
  }}
}};
const schema = {{properties: {{
  query: {{type: "string"}},
  raw: {{type: "object"}},
  enabled: {{type: "boolean"}},
  kinds: {{type: "array", items: {{enum: ["tasks", "memory"]}}}},
  status: {{type: ["string", "null"], default: null}},
  choice: {{enum: [1, "1"]}},
  score: {{type: "number"}}
}}}};
function form(name) {{
  const fields = buildFields(schema, element("div"));
  rememberToolFields(name, fields);
  return fields;
}}
const fields = form("search");
fields[0].value = "  draft  ";
fields[1].value = '{{"unfinished":';
fields[2].checked = true;
fields[3].choiceInputs[1].checked = true;
fields[4].value = "kept under null";
fields[5].value = '"1"';
fields[6].value = "0.26";
fields[0].listeners.input();
const restored = form("search");
const other = form("task_get");
endpointUrl.href = "http://localhost/mcp?project=b";
const otherEndpoint = form("search");
endpointUrl.href = "http://localhost/mcp?project=a";
restored[4].nullToggle.checked = false;
restored[4].nullToggle.onchange();
restored[4].nullToggle.listeners.change();
process.stdout.write(JSON.stringify({{
  keys: data.size,
  query: restored[0].value, raw: restored[1].value,
  enabled: restored[2].checked,
  kinds: restored[3].choiceInputs.map(option => option.checked),
  status: restored[4].value, choice: restored[5].value, score: restored[6].value,
  other: other[0].value, otherEndpoint: otherEndpoint[0].value,
  nullRestored: form("search")[4].nullToggle.checked
}}));
"""
    )
    result = subprocess.run([NODE, "-e", driver], capture_output=True, text=True, check=True)
    state = json.loads(result.stdout)
    assert state["other"] == state["otherEndpoint"] == ""
    if broken_storage:
        assert state["keys"] == 0
        assert state["query"] == ""
    else:
        assert state["keys"] == 1
        assert state["query"] == "  draft  "
        assert state["raw"] == '{"unfinished":'
        assert state["enabled"] is True
        assert state["kinds"] == [False, True]
        assert state["status"] == "kept under null"
        assert state["choice"] == '"1"'
        assert state["score"] == "0.26"
        assert state["nullRestored"] is False


def test_form_drafts_ignore_malformed_data_and_changed_fields():
    source = CONSOLE.read_text()
    functions = source[source.index("function buildFields(") : source.index("function show(")]
    driver = (
        DOM
        + functions
        + """
const location = {pathname: "/console"};
const endpointUrl = {href: "http://localhost/mcp"};
let saved = "{";
const localStorage = {getItem() {return saved;}};
const schema = {properties: {
  choice: {enum: ["new"], default: "new"}, count: {type: "integer", default: 2}
}};
function form() {
  const fields = buildFields(schema, element("div"));
  rememberToolFields("search", fields);
  return readFields(fields);
}
const malformed = form();
saved = JSON.stringify({
  choice: {kind: "choice", value: '"removed"'},
  count: {kind: "string", value: "old"}, removed: {kind: "string", value: "gone"}
});
process.stdout.write(JSON.stringify({malformed, changed: form()}));
"""
    )
    result = subprocess.run([NODE, "-e", driver], capture_output=True, text=True, check=True)
    state = json.loads(result.stdout)
    assert state["malformed"] == state["changed"] == {"choice": "new", "count": 2}


@pytest.mark.parametrize("kind", ["integer", "number"])
def test_numeric_exponent_uses_browser_value(kind):
    assert render({"type": kind, "default": "1e3"})["values"] == {"value": 1000}


@pytest.mark.parametrize(
    "kind,raw,bad_input",
    [("integer", "1.5", False), ("number", "1e999", False), ("number", "", True)],
)
def test_invalid_numbers_are_not_truncated_or_sent_as_null(kind, raw, bad_input):
    source = CONSOLE.read_text()
    functions = source[source.index("function buildFields(") : source.index("function show(")]
    driver = (
        DOM
        + functions
        + f"""
const input = buildField("value", {{type: {json.dumps(kind)}}}, false, element("div"));
input.value = {json.dumps(raw)};
input.validity.badInput = {json.dumps(bad_input)};
try {{
  readFields([input]);
  throw Error("invalid input was accepted");
}} catch (error) {{
  if (!error.message.startsWith("value: enter a valid")) throw error;
}}
"""
    )
    subprocess.run([NODE, "-e", driver], capture_output=True, text=True, check=True)
