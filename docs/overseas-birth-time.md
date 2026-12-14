# 海外出生地与排盘时间

## 地点

`GET /api/bazi/cities?q=廣東陽春&language=zh-Hant` 使用本地 [GeoNames 城市数据](https://www.geonames.org/)（CC BY 4.0），以 OpenCC 扩充简繁别名，以 Babel 提供国家与地区名称。语言可选 `zh-Hans` 或 `zh-Hant`，默认繁体。空查询返回常用城市。部署设置的 `BAZI_ALLOWED_TIMEZONES` 同时限制搜索和排盘。

提交时应同时传回选中结果的 `city_id` 与 `label`。独立排盘的地点字段为 `birthplace`，档案与游客分析使用 `birth_location`。旧标签仍可解析。没有唯一匹配时由用户选择。同名且同地区的地点会附上坐标。城市坐标代表地点中心，未精确到出生地址。

## 时间模式

出生日期和时间均按出生地的钟表记录输入。农历先换算公历，再解析历史时区。遇到重复时间须指定 `fold`，第一次为 0，第二次为 1。跳过的时间无法排盘。

| 模式 | use_true_solar | equation_of_time | time_correction_method |
|---|---|---|---|
| 当地钟表时间 | false | false | none |
| 地方平太阳时（默认） | true | false | longitude_only |
| 真太阳时 | true | true | apparent_solar |

真太阳时在地方平太阳时上加均时差，使用出生瞬间的 UTC 时间计算。年柱、月柱和大运沿用同一物理瞬间判断节气。日柱、时柱按所选模式计算。结果的 `birth_context.correction_seconds` 已包含全部校正，`equation_seconds` 为其中的均时差部分，展示时不可重复相加。

公式采用[美国海军天文台的太阳坐标近似算法](https://aa.usno.navy.mil/faq/sun_approx)，应用支持 UTC 1800 至 2199 年。用独立的 Swiss Ephemeris 2.10.03 对照该区间每天 UTC 正午的 146,097 个时刻，按整数秒取整后的最大样本差约 3.90 秒。该结果仅衡量均时差近似，未涵盖城市坐标、历史时区或出生记录误差。距换日或时辰边界 5 秒以内会显示提示。

## 回归验证

常规测试执行 `python -m pytest app/test/bazi_engine`。可在独立校验环境安装 `pyswisseph==2.10.3.2` 并从后端根目录运行下列代码复核每日样本。生产服务不依赖该库。

```python
from datetime import datetime, timedelta, timezone
import swisseph as swe
from app.bazi_engine.calendar import equation_seconds

start = datetime(1800, 1, 1, 12, tzinfo=timezone.utc)
end = datetime(2200, 1, 1, 12, tzinfo=timezone.utc)
def difference(t):
    jd = swe.julday(t.year, t.month, t.day, 12)
    return abs(equation_seconds(t) - swe.time_equ(jd) * 86400), t

print(max(difference(start + timedelta(days=i)) for i in range((end - start).days)))
```
