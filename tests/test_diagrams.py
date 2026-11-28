"""Test the diagram engine by generating sample SVGs."""
import os
import pytest
from scintillate.engines.diagrams import create_flowchart, create_diagram
from scintillate.utils.svg_builder import SVGBuilder


def test_whole_field_numeric_text_binding_renders(tmp_path):
    """A box whose text is a whole-field numeric binding must not crash drawsvg."""
    from scintillate.engines.sketch_interpreter import render_from_spec

    spec = {
        "params": [{"name": "v", "min": 0, "max": 1, "step": 0.1, "value": 0.5}],
        "elements": [{"type": "box", "id": "b1", "x": 0, "y": 0, "w": 80, "h": 40, "text": "{{v}}"}],
        "connections": [],
    }
    out = tmp_path / "numeric_text.svg"
    render_from_spec(spec, str(out))
    assert out.is_file()
    svg = out.read_text(encoding="utf-8")
    assert "0.5" in svg


def test_create_basic_flowchart(tmp_path):
    out = str(tmp_path / "flowchart.svg")
    nodes = [
        {"id": "data", "text": "Raw Data", "x": -200, "y": 0, "color": "secondary"},
        {"id": "process", "text": "Analysis", "x": 0, "y": 0},
        {"id": "result", "text": "Figure", "x": 200, "y": 0, "shape": "circle"},
    ]
    edges = [
        {"from": "data", "to": "process", "label": "load"},
        {"from": "process", "to": "result", "label": "render"},
    ]
    result = create_flowchart(nodes, edges, out)
    assert result == out
    assert os.path.exists(out)

    with open(out) as f:
        content = f.read()
        assert "<svg" in content
        assert "Raw Data" in content
        assert "Analysis" in content
        assert "Figure" in content
        assert "load" in content
        assert "render" in content


def test_diamond_shape(tmp_path):
    """Diamond (decision) nodes should render without error."""
    out = str(tmp_path / "diamond.svg")
    nodes = [
        {"id": "start", "text": "Start", "x": 0, "y": -100, "shape": "box"},
        {"id": "decide", "text": "OK?", "x": 0, "y": 0, "shape": "diamond"},
        {"id": "yes", "text": "Yes", "x": -150, "y": 100, "shape": "circle"},
        {"id": "no", "text": "No", "x": 150, "y": 100, "shape": "circle"},
    ]
    edges = [
        {"from": "start", "to": "decide"},
        {"from": "decide", "to": "yes", "label": "yes"},
        {"from": "decide", "to": "no", "label": "no"},
    ]
    result = create_flowchart(nodes, edges, out)
    assert os.path.exists(result)
    content = open(result).read()
    assert "OK?" in content


def test_orthogonal_routing(tmp_path):
    out = str(tmp_path / "ortho.svg")
    nodes = [
        {"id": "a", "text": "A", "x": -100, "y": -100},
        {"id": "b", "text": "B", "x": 100, "y": 100},
    ]
    edges = [
        {"from": "a", "to": "b", "route": "orthogonal"},
    ]
    result = create_flowchart(nodes, edges, out)
    assert os.path.exists(result)


def test_unsupported_shape(tmp_path):
    nodes = [{"id": "x", "text": "X", "x": 0, "y": 0, "shape": "hexagon"}]
    with pytest.raises(ValueError, match="Unknown element type"):
        create_flowchart(nodes, [], str(tmp_path / "fail.svg"))


def test_missing_edge_element(tmp_path):
    nodes = [{"id": "a", "text": "A", "x": 0, "y": 0}]
    edges = [{"from": "a", "to": "nonexistent"}]
    with pytest.raises(ValueError, match="element not found"):
        create_flowchart(nodes, edges, str(tmp_path / "fail.svg"))


def test_custom_dimensions(tmp_path):
    """Passing custom width/height should not crash."""
    out = str(tmp_path / "wide.svg")
    nodes = [{"id": "a", "text": "Wide", "x": 0, "y": 0}]
    result = create_flowchart(nodes, [], out, width=1200, height=400)
    assert os.path.exists(result)


def test_component_rendering(tmp_path):
    """Test that registered components can be rendered as nodes."""
    from scintillate.components import get_registry
    from scintillate.components.standard import load_standard_components
    
    load_standard_components(get_registry())
    
    out = str(tmp_path / "comp.svg")
    nodes = [
        {"id": "v1", "text": "V", "x": 0, "y": 0, "shape": "source_v"},
        {"id": "r1", "text": "R", "x": 100, "y": 0, "shape": "resistor"},
    ]
    edges = [{"from": "v1", "to": "r1"}]
    result = create_flowchart(nodes, edges, out)
    
    assert os.path.exists(result)
    with open(result) as f:
        content = f.read()
        assert "V" in content
        assert "R" in content
        # There should be embedded SVGs internally, so > 1.
        assert content.count("<svg") > 1


def test_callout_with_explicit_anchor(tmp_path):
    out = str(tmp_path / "callout_explicit.svg")
    builder = SVGBuilder(width=400, height=300)
    builder.add_callout(100, 80, "Label", anchor_x=20, anchor_y=30, element_id="c1")
    builder.save(out)

    with open(out) as f:
        content = f.read()
    assert "Label" in content
    assert "<circle" in content
    assert "<path" in content


def test_callout_with_anchor_id(tmp_path):
    out = str(tmp_path / "callout_anchor_id.svg")
    builder = SVGBuilder(width=400, height=300)
    builder.add_box(40, 40, 60, 40, text="Box", element_id="box1")
    builder.add_callout(140, 40, "Note", anchor_id="box1", element_id="c2")
    builder.save(out)

    with open(out) as f:
        content = f.read()
    assert "Note" in content
    assert content.count("<circle") == 1
    assert "<path" in content


def test_callout_without_anchor(tmp_path):
    out = str(tmp_path / "callout_plain.svg")
    builder = SVGBuilder(width=400, height=300)
    builder.add_callout(100, 80, "Plain note", element_id="c3")
    builder.save(out)

    with open(out) as f:
        content = f.read()
    assert "Plain note" in content
    assert "<line" not in content
    assert "<circle" not in content


def test_create_diagram_callout(tmp_path):
    out = str(tmp_path / "diagram_callout.svg")
    elements = [
        {"type": "box", "id": "target", "text": "Target", "x": 0, "y": 0},
        {"type": "callout", "id": "note", "text": "Important", "x": 160, "y": -60, "anchor": "target"},
    ]
    result = create_flowchart(elements, [], out)
    assert os.path.exists(result)
    with open(result) as f:
        content = f.read()
    assert "Important" in content
    assert "<path" in content


# ---- Legend element (P3-E) ──────────────────────────────────────────────


def test_svgbuilder_legend_basic(tmp_path):
    """SVGBuilder.add_legend renders a bordered panel with swatch+label rows."""
    from scintillate.utils.svg_builder import SVGBuilder

    b = SVGBuilder(400, 300)
    b.add_legend(
        0, 0, 180, 120,
        entries=[
            {"label": "Signal A", "color": "primary"},
            {"label": "Signal B", "color": "#D55E00"},
            {"label": "Control", "color": "accent"},
        ],
        title="Conditions",
        element_id="leg1",
    )
    out = str(tmp_path / "legend_basic.svg")
    b.save(out)
    content = open(out).read()

    # Panel border + at least one rect swatch
    assert "<rect" in content
    assert "Conditions" in content
    assert "Signal A" in content
    assert "Signal B" in content
    assert "Control" in content
    # element_id should be registered for connections
    assert "leg1" in content


def test_svgbuilder_legend_circle_swatch(tmp_path):
    """Per-entry swatch_shape='circle' renders a <circle> swatch."""
    from scintillate.utils.svg_builder import SVGBuilder

    b = SVGBuilder(400, 300)
    b.add_legend(
        0, 0, 160, 100,
        entries=[
            {"label": "X", "color": "#0072B2", "swatch_shape": "circle"},
            {"label": "Y", "color": "#009E73", "swatch_shape": "circle"},
        ],
        swatch_shape="rect",
    )
    out = str(tmp_path / "legend_circle.svg")
    b.save(out)
    content = open(out).read()
    assert "<circle" in content
    assert ">X<" in content or "X" in content


def test_svgbuilder_legend_no_title(tmp_path):
    """A legend without a title still renders entries."""
    from scintillate.utils.svg_builder import SVGBuilder

    b = SVGBuilder(400, 300)
    b.add_legend(
        0, 0, 140, 90,
        entries=[{"label": "only", "color": "secondary"}],
    )
    out = str(tmp_path / "legend_notitle.svg")
    b.save(out)
    content = open(out).read()
    assert "only" in content
    assert "<rect" in content


def test_svgbuilder_legend_dashed_border(tmp_path):
    """stroke_dash on the legend panel border is honoured."""
    from scintillate.utils.svg_builder import SVGBuilder

    b = SVGBuilder(400, 300)
    b.add_legend(
        0, 0, 140, 90,
        entries=[{"label": "d", "color": "primary"}],
        stroke_dash="5,3",
    )
    out = str(tmp_path / "legend_dash.svg")
    b.save(out)
    content = open(out).read()
    assert "stroke-dasharray" in content


def test_svgbuilder_legend_connection(tmp_path):
    """A legend registered with an id can be the endpoint of a connection."""
    from scintillate.utils.svg_builder import SVGBuilder

    b = SVGBuilder(400, 300)
    b.add_box(0, 0, 60, 40, text="Src", element_id="src")
    b.add_legend(150, 0, 120, 80, entries=[{"label": "L", "color": "primary"}],
                 element_id="leg")
    b.add_arrow("src", "leg")
    out = str(tmp_path / "legend_conn.svg")
    b.save(out)
    content = open(out).read()
    assert "<path" in content


def test_diagram_legend_element(tmp_path):
    """create_diagram accepts a 'legend' element type and renders it."""
    from scintillate.engines.diagrams import create_diagram

    elements = [
        {"type": "box", "id": "b1", "x": -200, "y": 0, "text": "Data"},
        {
            "type": "legend", "id": "leg", "x": 200, "y": 0,
            "w": 200, "h": 140, "title": "Legend",
            "color": "#333333",
            "entries": [
                {"label": "Series A", "color": "#0072B2"},
                {"label": "Series B", "color": "#D55E00", "swatch_shape": "circle"},
            ],
        },
    ]
    connections = [{"from": "b1", "to": "leg"}]
    out = create_diagram(elements, connections, str(tmp_path / "diag_legend.svg"))
    content = open(out).read()
    assert "Legend" in content
    assert "Series A" in content
    assert "Series B" in content
    assert "<rect" in content
    assert "<circle" in content
    # connection should have been drawn (path element)
    assert "<path" in content


def test_diagram_legend_default_size(tmp_path):
    """A legend element with no w/h uses sensible defaults and still renders."""
    from scintillate.engines.diagrams import create_diagram

    elements = [
        {
            "type": "legend", "id": "leg", "x": 0, "y": 0,
            "entries": [{"label": "ok", "color": "primary"}],
        },
    ]
    out = create_diagram(elements, [], str(tmp_path / "diag_legend_default.svg"))
    content = open(out).read()
    assert "ok" in content


def test_diagram_legend_in_schema_enum():
    """The sketch interpreter schema should list 'legend' in the element type enum."""
    from scintillate.engines.sketch_interpreter import DIAGRAM_SCHEMA, SKETCH_PROMPT

    el_props = DIAGRAM_SCHEMA["properties"]["elements"]["items"]["properties"]
    assert "legend" in el_props["type"]["enum"]
    # legend-specific fields present
    assert "entries" in el_props
    assert "title" in el_props
    assert "swatch_shape" in el_props
    # prompt documents the legend type
    assert "| legend |" in SKETCH_PROMPT
    assert "legend" in SKETCH_PROMPT.split("IMPORTANT")[1]


def test_textblock_element_renders_and_wraps(tmp_path):
    out = str(tmp_path / "textblock.svg")
    elements = [
        {
            "type": "textblock",
            "id": "note",
            "x": 0,
            "y": 0,
            "w": 240,
            "h": 140,
            "text": "This is a long text block that should wrap into multiple lines.\nSecond paragraph stays separate.",
            "color": "secondary",
            "align": "left",
            "padding": 10,
        },
    ]
    result = create_diagram(elements, [], out)
    assert os.path.exists(result)
    content = open(result).read()
    assert "<svg" in content
    assert "text-anchor=\"start\"" in content
    assert "rx=\"6\"" in content
    assert "This is a long" in content
    assert "that should wrap into" in content
    assert "multiple lines." in content
    assert "Second paragraph" in content


def test_textblock_alignment_center_and_right(tmp_path):
    builder = SVGBuilder(width=300, height=200)
    builder.add_textblock(0, 0, 180, 90, "Center aligned", align="center", element_id="c")
    builder.add_textblock(0, 120, 180, 90, "Right aligned", align="right", element_id="r")
    svg = builder.get_svg_string()
    assert svg.count("<text") == 2
    assert 'text-anchor="middle"' in svg
    assert 'text-anchor="end"' in svg
