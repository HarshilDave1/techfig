"""Regression against actual final Smart legend; no model calls."""
import json
import socket
import copy
import xml.etree.ElementTree as ET
from pathlib import Path
import pytest
from scintillate.engines.diagrams import create_diagram
from scintillate.engines.sketch_interpreter import render_from_spec

ROOT=Path('/home/llamapc/.hermes/reports/scintillate-models-20261102/generation-null-content/run491/final-live')

@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def deny(*a,**kw):
        raise AssertionError('offline final-render test')
    monkeypatch.setattr(socket.socket,'connect',deny)
    monkeypatch.setattr(socket,'create_connection',deny)
    monkeypatch.setattr(socket,'getaddrinfo',deny)

@pytest.mark.parametrize('public', [False,True])
def test_actual_smart_legend_contains_all_five_rows_and_title(tmp_path, public):
    spec=json.loads((ROOT/'smart-spec.json').read_text())
    before=copy.deepcopy(spec)
    out=tmp_path/'smart.svg'
    if public:
        render_from_spec(spec,str(out))
    else:
        create_diagram(spec['elements'],[],str(out),width=1200,height=800)
    assert spec==before
    root=ET.parse(out).getroot()
    group=next(e for e in root.iter() if e.get('id')=='spec_legend')
    border=next(e for e in group if e.tag.endswith('}rect'))
    l,t,w,h=[float(border.get(k)) for k in ('x','y','width','height')]
    view=[float(n) for n in root.get('viewBox').split()]
    assert view[1]<=t and t+h<=view[1]+view[3]
    texts=[e for e in group if e.tag.endswith('}text')]
    assert len(texts)==6
    for text in texts:
        x,y,size=[float(text.get(k)) for k in ('x','y','font-size')]
        assert l<=x and x+len(text.text)*size*.6<=l+w
        assert t+size<=y and y+size*.3<t+h
    # Preserve authored top edge: growing upward would collide with the note.
    assert t==pytest.approx(290)

@pytest.mark.parametrize('font_size', [10,24])
def test_legend_fitting_uses_actual_style_font(tmp_path,font_size):
    out=tmp_path/'legend.svg'
    create_diagram([{'type':'legend','id':'legend','x':0,'y':350,'w':20,'h':10,
                     'title':'Heading','entries':[{'label':'long row label','color':'red'}]*5}],
                   [],str(out),style_config={'font_size':font_size})
    root=ET.parse(out).getroot()
    group=next(e for e in root.iter() if e.get('id')=='legend')
    box=next(e for e in group if e.tag.endswith('}rect'))
    t,h=float(box.get('y')),float(box.get('height'))
    for text in group:
        if text.tag.endswith('}text'):
            assert float(text.get('y'))+font_size*.3<t+h
