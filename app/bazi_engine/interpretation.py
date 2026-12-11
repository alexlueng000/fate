"""Deterministic evidence and validated AI interpretation contracts."""
import hashlib
import json
from typing import Literal
from pydantic import Field, field_validator, model_validator
from .schemas import StrictModel, Pillar, FourPillars
from .enrichment import enrich_chart
from .relations import analyze_four_pillars_relations

VERSION = 'interpretation-1'
POSITIONS = {'year': '年柱', 'month': '月柱', 'day': '日柱', 'hour': '时柱'}
TIANYI = dict(zip('甲乙丙丁戊己庚辛壬癸', ['丑未', '子申', '亥酉', '亥酉', '丑未', '子申', '丑未', '寅午', '卯巳', '卯巳']))
LU = dict(zip('甲乙丙丁戊己庚辛壬癸', '寅卯巳午巳午申酉亥子'))


def facts_for(chart):
    raw = (chart or {}).get('mingpan', chart or {})
    pillars = {key: Pillar.from_legacy(raw.get('four_pillars', {}).get(key)) for key in POSITIONS}
    canonical = {key: [p.stem, p.branch] for key, p in pillars.items()}
    source = {key: raw.get(key) for key in ('gender', 'solar_date', 'calculation_version', 'time_correction_method')}
    source['four_pillars'] = canonical
    fingerprint = hashlib.sha256(json.dumps(source, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    enriched = enrich_chart({'four_pillars': canonical})
    rooting = [{'position': key, 'branch': pillars[key].branch, 'stem': h['stem'], 'role': h['role']}
        for key, detail in enriched['pillar_details'].items() for h in detail['hidden_stems']
        if h['element'] == enriched['day_master_element']]
    shensha = []
    day = pillars['day'].stem
    # v1 uses day stem for Tianyi/Lu, year and day branches for Yima/Taohua.
    for key, p in pillars.items():
        for name, targets in [('天乙贵人', TIANYI[day]), ('禄神', LU[day])]:
            if p.branch in targets:
                shensha.append({'name': name, 'position': key, 'basis': f'以日干{day}查地支{targets}；{POSITIONS[key]}见{p.branch}'})
        for source_key in ('year', 'day'):
            branch = pillars[source_key].branch
            for group, horse, peach in [('申子辰', '寅', '酉'), ('寅午戌', '申', '卯'), ('巳酉丑', '亥', '午'), ('亥卯未', '巳', '子')]:
                if branch not in group:
                    continue
                for name, target in [('驿马', horse), ('桃花', peach)]:
                    if p.branch == target:
                        shensha.append({'name': name, 'position': key, 'basis': f'以{POSITIONS[source_key]}地支{branch}所属{group}组查{target}；{POSITIONS[key]}见{target}'})
    return fingerprint, {**enriched, 'month_branch': pillars['month'].branch,
        'same_element_roots': rooting,
        'visible_stems': [{'position': key, 'stem': p.stem} for key, p in pillars.items()],
        'relations': [r.model_dump(mode='json') for r in analyze_four_pillars_relations(FourPillars(**pillars))],
        'shensha': shensha, 'rules_version': VERSION,
        'method': '神煞仅含天乙贵人、禄神、驿马、桃花；为辅助标记，不单独推断吉凶。五行计数不代表力量。'}


class Finding(StrictModel):
    label: str = Field(min_length=1, max_length=60)
    basis: list[str] = Field(min_length=1, max_length=8)
    uncertain: bool


class StrengthFinding(Finding):
    label: Literal['身强', '偏强', '中和', '偏弱', '身弱', '从强', '从弱', '无法确定']

    @field_validator('label', mode='before')
    @classmethod
    def normalize_label(cls, value):
        # Only normalize explicit synonyms; never infer from narrative text.
        if not isinstance(value, str):
            return value
        value = value.strip()
        aliases = {
            '日主身强': '身强', '日主偏强': '偏强', '身偏强': '偏强',
            '日主中和': '中和', '日主偏弱': '偏弱', '身偏弱': '偏弱',
            '日主身弱': '身弱', '日主从强': '从强', '日主从弱': '从弱',
        }
        return aliases.get(value, value)


class ElementAdvice(StrictModel):
    elements: list[Literal['木', '火', '土', '金', '水']] = Field(max_length=5)
    basis: list[str] = Field(min_length=1, max_length=8)
    uncertain: bool


class Interpretation(StrictModel):
    strength: StrengthFinding
    pattern: Finding
    useful: ElementAdvice
    unfavorable: ElementAdvice
    climate: ElementAdvice
    summary: str = Field(min_length=1, max_length=800)
    report: str = Field(min_length=1, max_length=12000)

    @model_validator(mode='after')
    def coherent_advice(self):
        for finding in (self.strength, self.pattern):
            if finding.uncertain and finding.label != '无法确定':
                raise ValueError('uncertain findings must be explicit')
        if set(self.useful.elements) & set(self.unfavorable.elements):
            raise ValueError('useful and unfavorable elements overlap')
        for item in (self.useful, self.unfavorable, self.climate):
            if item.uncertain and item.elements:
                raise ValueError('uncertain advice must not label elements')
        return self
