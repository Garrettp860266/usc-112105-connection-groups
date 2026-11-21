# 社区互助邀约资料约定

合成社区活动与联络偏好。活动签到、居民确认关系、许可是不同资料。

## residents

原小组、可活动时段、当前许可途径与是否愿意牵线。代码均为虚构。

字段 `resident`, `ward`, `availability`, `old_group`, `allowed_channels`, `introduce`。

## sessions

已举办场次与承办点名单是否覆盖全场。原小组 craft 在下一季解散。

字段 `session`, `series`, `host`, `day`, `complete`。

## attendance

本地代码可能指向多位候选居民，不能重复当作多个人参加。walk_pair 是观察到的双人同行类型，同一场次按 pair_label 将两人作同组；只有恰好两位居民均可识别才算成对。co_attendance 仅为同场。

字段 `attendance`, `session`, `token`, `candidates`, `time_kind`, `observation`, `pair_label`。

## relationship_reports

confirmed 是本人确认的持续关系。撤回从 effective 起生效，seen_on 是系统获知日期。关系未获确认时，跨至少两个不同自然日的明确同行作为活动内联系证据，以最近四周为观测窗口；同场只能算潜在接触。

字段 `report`, `a`, `b`, `state`, `effective`, `seen_on`, `target`。

## permission_updates

此记录替换现行途径和牵线许可。受托社工见本街区个案，活动主办人只获知获准直接联络且被安排参加自己活动的对象。

字段 `revision`, `resident`, `effective`, `seen_on`, `allowed_channels`, `introduce`。

## next_sessions

下季活动选项，每个计划一组场次，一个人可同时候选多个活动，只有时段可行且未承诺其他同一时段的才可被安排。桥接邀请要求跟场的介绍人且其名额也在 capacity 内。

字段 `session`, `plan`, `site`, `time_kind`, `capacity`, `requires_host`, `allowed_ward`。

## invite_history

实际发出的邀约及回应。accepted 已占名额，sent 暂保留，declined 释放。更新以 received_on 为准。

字段 `update`, `invitation`, `session`, `resident`, `role`, `state`, `received_on`。
