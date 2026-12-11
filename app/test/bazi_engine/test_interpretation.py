import pytest
from pydantic import ValidationError
from app.bazi_engine.interpretation import facts_for, Interpretation


CHART = {'four_pillars': {'year': ['癸', '酉'], 'month': ['乙', '卯'], 'day': ['己', '丑'], 'hour': ['丁', '卯']}}


def result():
    finding = {'label': '无法确定', 'basis': ['月支卯，需综合通根生扶'], 'uncertain': True}
    advice = {'elements': [], 'basis': ['证据不足'], 'uncertain': True}
    return dict(strength=finding, pattern=finding, useful=advice, unfavorable=advice, climate=advice, summary='需结合整体判断', report='证据与局限说明')


def test_fingerprint_ignores_enrichment_but_tracks_birth_and_pillars():
    key, facts = facts_for(CHART)
    assert facts_for({'mingpan': {**CHART, 'enrichment_version': 'new'}})[0] == key
    assert facts_for({**CHART, 'solar_date': '1993-03-09 07:00:00'})[0] != key
    assert facts['month_branch'] == '卯'
    assert facts['shensha'] == []
    _, example = facts_for({'four_pillars': {**CHART['four_pillars'], 'day': ['甲', '子']}})
    assert any(s['name'] == '桃花' and s['position'] == 'year' for s in example['shensha'])
    assert not any(s['name'] == '天乙贵人' for s in facts['shensha'])


def test_invalid_pillars_do_not_generate_evidence():
    with pytest.raises(ValueError):
        facts_for({})


def test_uncertainty_and_conflicting_advice_validation():
    assert Interpretation.model_validate(result()).strength.uncertain
    bad = result()
    bad['useful'] = {'elements': ['木'], 'basis': ['test'], 'uncertain': True}
    with pytest.raises(ValidationError): Interpretation.model_validate(bad)
    bad['useful']['uncertain'] = False
    bad['unfavorable'] = bad['useful']
    with pytest.raises(ValidationError): Interpretation.model_validate(bad)


@pytest.mark.parametrize('label, expected', [('日主偏弱', '偏弱'), ('身偏强', '偏强'), (' 身弱 ', '身弱')])
def test_strength_normalizes_explicit_aliases(label, expected):
    payload = result()
    payload['strength'] = {'label': label, 'basis': ['test'], 'uncertain': False}
    assert Interpretation.model_validate(payload).strength.label == expected


def test_strength_schema_and_unknown_label():
    schema = Interpretation.model_json_schema()
    assert schema['$defs']['StrengthFinding']['properties']['label']['enum'] == [
        '身强', '偏强', '中和', '偏弱', '身弱', '从强', '从弱', '无法确定']
    payload = result()
    payload['strength'] = {'label': '可能偏弱也可能从弱', 'basis': ['test'], 'uncertain': False}
    with pytest.raises(ValidationError) as exc:
        Interpretation.model_validate(payload)
    assert exc.value.errors()[0]['loc'] == ('strength', 'label')
