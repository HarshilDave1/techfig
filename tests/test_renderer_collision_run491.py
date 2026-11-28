"""Offline final-SVG regressions from retained actual provider responses."""
import json
import socket
from pathlib import Path
import xml.etree.ElementTree as ET

import pytest

from scintillate.engines.diagrams import create_diagram
from scintillate.engines.sketch_interpreter import render_from_spec

REPORTS = Path('/home/llamapc/.hermes/reports/scintillate-models-20261102/generation-null-content')


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def blocked(*args, **kwargs):
        raise AssertionError('network forbidden in offline renderer tests')
    monkeypatch.setattr(socket.socket, 'connect', blocked)
    monkeypatch.setattr(socket, 'create_connection', blocked)


def render(tmp_path, elements, width=1200, height=800):
    output = tmp_path / 'final.svg'
    create_diagram(elements, [], str(output), width=width, height=height)
    root = ET.parse(output).getroot()
    return {''.join(t.itertext()): t for t in root.iter() if t.tag.endswith('}text')}


@pytest.mark.parametrize('source', ['run486/live/fast-spec.json', 'run489/smart-live/smart-spec.json'])
def test_actual_provider_final_svg_background_does_not_displace_labels(tmp_path, source):
    spec = json.loads((REPORTS / source).read_text())
    texts = render(tmp_path, spec['elements'])
    control = render(tmp_path, [el for el in spec['elements'] if el.get('id') != 'bg'])
    for el in spec['elements']:
        if el['type'] == 'text':
            # Allow real text/text corrections, but the backdrop must have no
            # effect on placement compared with the identical background-free SVG.
            assert float(texts[el['text']].attrib['y']) == pytest.approx(
                float(control[el['text']].attrib['y']))
            assert abs(float(texts[el['text']].attrib['y'])) < 400
            assert texts[el['text']].get('fill') == el['color']
    # Exercise the public reconstruction pipeline as well as the core renderer.
    output = tmp_path / 'reconstruct.svg'
    render_from_spec(spec, str(output))
    root = ET.parse(output).getroot()
    labels = {''.join(t.itertext()): t for t in root.iter() if t.tag.endswith('}text')}
    for el in spec['elements']:
        if el['type'] == 'text':
            assert abs(float(labels[el['text']].attrib['y'])) < 400
            assert labels[el['text']].get('fill') == el['color']


def test_final_svg_panel_containment_survives_all_collision_phases(tmp_path):
    elements = [dict(type='box', x=0, y=0, w=240, h=80),
                dict(type='text', x=0, y=28, text='first', font_size=14),
                dict(type='text', x=0, y=28, text='second', font_size=14)]
    texts = render(tmp_path, elements)
    ys = [float(texts[t].attrib['y']) for t in ('first', 'second')]
    assert all(-33 <= y <= 33 for y in ys)
    assert abs(ys[0] - ys[1]) >= 16


@pytest.mark.parametrize('background', [
    {'role': 'background'}, {'layer': 'decor'}, {'background': True},
    {'w': 300, 'h': 200},
])
def test_final_svg_background_policy_uses_actual_canvas(tmp_path, background):
    elements = [dict(type='box', x=0, y=0, w=40, h=40),
                dict(type='text', x=0, y=19, text='label', font_size=14)]
    elements[0].update(background)
    texts = render(tmp_path, elements, width=300, height=200)
    assert float(texts['label'].attrib['y']) == 19
    assert elements[1]['y'] == 19


def test_final_svg_phase3_does_not_reenter_solid_shape(tmp_path):
    texts = render(tmp_path, [dict(type='circle', x=0, y=25, r=10),
                              dict(type='text', x=0, y=0, text='first', font_size=14),
                              dict(type='text', x=0, y=8, text='second', font_size=14)])
    ys = [float(texts[t].attrib['y']) for t in ('first', 'second')]
    assert abs(ys[0] - ys[1]) >= 16
    assert all(y <= 4 or y >= 46 for y in ys)


def test_final_svg_partial_shape_boundary_still_avoided(tmp_path):
    texts = render(tmp_path, [dict(type='box', x=0, y=0, w=100, h=60),
                              dict(type='text', x=0, y=29, text='edge', font_size=14)])
    assert float(texts['edge'].attrib['y']) >= 41
