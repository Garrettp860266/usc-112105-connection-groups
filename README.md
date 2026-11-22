# 社区互助邀约

合成社区活动与联络偏好。活动签到、居民确认关系、许可是不同资料。

项目使用 Python 3.11.2 标准库。资料按来源表以 UTF-8 JSON Lines 保存，每行是一条记录。缺失值写作 `null`，其业务含义见资料约定。列名见 `data/manifest.json`，编号由各资料表原样保留。

[资料约定](docs/materials.md)说明各表的来源、时间及关联语义。[分析规则与报告解读](docs/analysis.md)说明联系证据分级、三态分类、共享约束组合规划、邀约处置与角色最小披露视图。从项目根目录可检查资料能否读取  

```sh
python3 inspect_inputs.py
python3 -m unittest discover -s tests -v
```

## 联系缺口与邀约规划

`outreach` 包在不扩大居民联络许可的前提下，把签到、关系确认/撤回、许可更新与邀约回应当成不同资料处理：

- 持续联系（未撤回确认 / 跨两个自然日的明确同行）与同场接触机会严格分级；
- 身份多候选保留不确定范围，承办点缺资料只形成盲区，不推断无联系；
- 撤回从生效日起失效，不再作为可介绍的桥梁；
- 按街区、时段、原小组（craft 下季解散）比较三态人数，并给出不确定记录消解后的缺联区间；
- 下季计划在同席名额、同时段、同一牵线人、已答应邀请的共享约束下做组合优化，并做敏感性估计；
- 邀约台账区分占座、释放、补问与阻断，避免重复打扰；
- 受托社工、活动负责人、运营人员各有最小披露视图。

```sh
# 文字报告 / JSON / 角色视图
python3 -m outreach.cli --as-of 2026-08-25
python3 -m outreach.cli --as-of 2026-08-25 --json
python3 -m outreach.cli --view caseworker --ward south
python3 -m outreach.cli --view host --session n3
python3 -m outreach.cli --view operations
```
