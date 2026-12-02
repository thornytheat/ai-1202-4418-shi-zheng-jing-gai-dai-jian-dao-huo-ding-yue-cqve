"""Typed configuration for ordering-trial programs and their rule arms.

The administrative document is stored as one ``experiments`` edition.  Its
shape is intentionally tolerant of the vocabulary used by operations teams
(``groups``/``arms``/``rules``, ``version``/``rule_version``,
``strategy``/``order`` ...); every normalized field is also emitted under the
canonical names used by the runtime and the statistics.
"""

from dataclasses import dataclass

from hashlib import sha256

from ..storage import Problem, as_object, key, many, whole

CURRENT = 'current'
TRIAL = 'trial'

CURRENT_VARIANTS = {
    'current', 'control', 'baseline', 'production', 'standard', 'plain', 'old',
    '现行', '现行排序', '对照', '对照组', '基线',
}
TRIAL_VARIANTS = {
    'trial', 'experiment', 'experimental', 'treatment', 'new', 'canary', 'beta',
    '试行', '试行排序', '试验', '实验', '新规则', '实验组',
}

STOPPED_STATES = {
    'stopped', 'stop', 'paused', 'pause', 'off', 'disabled', 'ended', 'closed',
    'halted', '停止', '暂停', '结束', '关闭',
}
RUNNING_STATES = {
    'running', 'run', 'active', 'on', 'enabled', 'started', 'live', 'open',
    '进行中', '运行', '启用', '开始',
}

STRATEGY_ALIASES = {
    # The production ordering: earliest measured arrival first, then stock and
    # supplier grade; relevance and identifier stay as stable tie-breaks.
    'current': 'current', 'baseline': 'current', 'standard': 'current',
    'production': 'current', 'plain': 'current', 'eta': 'current',
    'eta_first': 'current', 'earliest_eta': 'current', 'earliest': 'current',
    'arrival_first': 'current', '时效优先': 'current',
    # Balanced/diversified presentation across a catalog attribute.
    'diversified': 'diversified', 'diversify': 'diversified', 'diversity': 'diversified',
    'balanced': 'diversified', 'group_diversified': 'diversified',
    'round_robin': 'diversified', '分组均衡': 'diversified', '分散': 'diversified',
    # Supplier quality first.
    'quality': 'quality', 'grade': 'quality', 'supplier_grade': 'quality',
    'quality_first': 'quality', '质量优先': 'quality',
    # Retrieval relevance first (the fused search score).
    'relevance': 'relevance', 'relevance_first': 'relevance', 'bm25': 'relevance',
    'score_first': 'relevance', '相关优先': 'relevance',
}

ATTRIBUTE_ALIASES = {
    'district': 'stock_district', 'stock_district': 'stock_district',
    'area': 'stock_district', 'borough': 'stock_district', 'region': 'stock_district',
    '片区': 'stock_district', '分区': 'stock_district', '北区': 'stock_district',
    'category': 'bearing_class', 'bearing_class': 'bearing_class', 'class': 'bearing_class',
    'bearing': 'bearing_class', '承载': 'bearing_class', '承载等级': 'bearing_class',
    'source': 'source', 'origin': 'source', '来源': 'source', '登记点': 'source',
    'partner': 'supplier_pool', 'supplier': 'supplier_pool', 'supplier_pool': 'supplier_pool',
    '供应商': 'supplier_pool',
}

FAR_FUTURE = 4_102_444_800  # 2100-01-01T00:00:00Z


def first_value(raw, names, default=None):
    for name in names:
        if name in raw and raw[name] is not None:
            return raw[name]
    return default


def optional_text(raw, names, default=None, bound=120):
    value = first_value(raw, names)
    if value is None:
        return default
    if not isinstance(value, str) or not value.strip():
        return default if default is not None else ''
    return key(value, ','.join(names), bound)


def normalize_variant(raw, version, strategy):
    supplied = first_value(raw, ('variant', 'kind', 'arm_type', 'type', 'group_type'))
    if isinstance(supplied, str) and supplied.strip():
        token = supplied.strip().lower()
        if token in CURRENT_VARIANTS:
            return CURRENT
        if token in TRIAL_VARIANTS:
            return TRIAL
    token = str(version or '').strip().lower()
    if token in CURRENT_VARIANTS or token in ('current', 'baseline', 'control'):
        return CURRENT
    if strategy == 'current':
        return CURRENT
    return TRIAL


def normalize_strategy(raw, variant):
    supplied = first_value(raw, ('strategy', 'order', 'ordering', 'ranking', 'sort', 'sort_by', 'policy'))
    if supplied is None:
        return 'current' if variant == CURRENT else 'diversified'
    token = str(supplied).strip().lower().replace('-', '_').replace(' ', '_')
    canonical = STRATEGY_ALIASES.get(token)
    if canonical is None:
        # Unknown strategies are kept verbatim but routed through the stable
        # deterministic ranker so a new trial rule still produces an order.
        return token if all(ch.isalnum() or ch == '_' for ch in token) else 'diversified'
    return canonical


def text_list(value, field, bound=32):
    if value is None:
        return ()
    if isinstance(value, str):
        value = [value]
    rows = many(value, field, 64)
    out = []
    for item in rows:
        if not isinstance(item, str) or not item.strip():
            raise Problem('invalid_experiment', f'{field} entries must be non-empty strings')
        out.append(key(item, field, bound))
    return tuple(sorted(set(out)))


@dataclass(frozen=True)
class OrderingArm:
    """One adjudication arm: a group of subscriptions bound to one rule version."""

    group: str
    variant: str
    version: str
    strategy: str
    weight: int
    opens: int
    closes: int | None
    per_group: int | None = None
    attribute: str | None = None
    target_districts: tuple[str, ...] = ()
    target_categories: tuple[str, ...] = ()
    salt: str | None = None

    @classmethod
    def read(cls, raw, program_effective_at, index, program_targets=None):
        row = as_object(raw, f'experiment group {index + 1}')
        opens_raw = first_value(row, ('opens', 'starts', 'start', 'effective_at'))
        opens = whole(opens_raw, 'arm opens', low=0, high=9_007_199_254_740_991) \
            if opens_raw is not None else program_effective_at
        closes_raw = first_value(row, ('closes', 'ends', 'expires', 'expire_at', 'until'))
        closes = whole(closes_raw, 'arm closes', low=1, high=9_007_199_254_740_991) if closes_raw is not None else None
        if closes is not None and closes <= opens:
            raise Problem('invalid_window', 'experiment arm window must have a positive interval')
        version = optional_text(row, ('version', 'rule_version', 'order_version', 'revision', 'edition', 'rule'),
                                default=None)
        if not version:
            version = f'trial-{index + 1}'
        variant = normalize_variant(row, version, None)
        strategy = normalize_strategy(row, variant)
        group = optional_text(row, ('group', 'name', 'cohort', 'bucket_group', 'arm', 'key', 'id'),
                              default=None)
        if not group:
            group = CURRENT if variant == CURRENT else f'trial-{version}'
        weight_raw = first_value(row, ('weight', 'traffic', 'share', 'ratio', 'percent', 'pct'))
        weight = whole(weight_raw, 'arm weight', low=0, high=1_000_000) if weight_raw is not None else 1
        per_group_raw = first_value(row, ('per_group', 'max_per_group', 'group_cap', 'cap', 'diversity_cap'))
        per_group = whole(per_group_raw, 'per_group', low=1, high=1000) if per_group_raw is not None else None
        attribute_raw = first_value(row, ('attribute', 'group_by', 'diversity_attribute', 'dimension'))
        attribute = ATTRIBUTE_ALIASES.get(str(attribute_raw).strip().lower()) if attribute_raw is not None else None
        if attribute_raw is not None and attribute is None:
            raise Problem('unknown_group_attribute', str(attribute_raw))
        targets = as_object(first_value(row, ('targets', 'target', 'scope_filter'), default={}), 'arm targets') \
            if first_value(row, ('targets', 'target', 'scope_filter')) is not None else {}
        districts = text_list(first_value(row, ('districts', 'district', 'target_districts'),
                                          default=targets.get('districts', targets.get('district'))), 'target districts')
        categories = text_list(first_value(row, ('categories', 'category', 'target_categories'),
                                           default=targets.get('categories', targets.get('category'))), 'target categories')
        if program_targets:
            districts = tuple(sorted(set(districts) | set(program_targets.get('districts', ()))))
            categories = tuple(sorted(set(categories) | set(program_targets.get('categories', ()))))
        arm_salt = optional_text(row, ('salt', 'hash_salt', 'seed'), default=None, bound=200)
        return cls(group=group, variant=variant, version=version, strategy=strategy, weight=weight,
                   opens=opens, closes=closes, per_group=per_group, attribute=attribute,
                   target_districts=districts, target_categories=categories, salt=arm_salt)

    def open_at(self, at):
        return self.opens <= at and (self.closes is None or at < self.closes)

    def matches_demand(self, demand):
        district = getattr(demand, 'stock_district', None)
        category = getattr(demand, 'bearing_class', None)
        if self.target_districts and district not in self.target_districts:
            return False
        if self.target_categories and category not in self.target_categories:
            return False
        return True

    def document(self):
        return {'group': self.group, 'variant': self.variant, 'version': self.version,
                'strategy': self.strategy, 'weight': self.weight, 'opens': self.opens,
                'closes': self.closes, 'per_group': self.per_group, 'attribute': self.attribute,
                'target_districts': list(self.target_districts),
                'target_categories': list(self.target_categories), 'salt': self.salt}

    def describe(self):
        return {'group': self.group, 'variant': self.variant, 'version': self.version,
                'strategy': self.strategy, 'weight': self.weight,
                'window': {'opens': self.opens, 'closes': self.closes if self.closes is not None else FAR_FUTURE},
                'per_group': self.per_group, 'attribute': self.attribute,
                'target_districts': list(self.target_districts),
                'target_categories': list(self.target_categories)}


@dataclass(frozen=True)
class ExperimentProgram:
    """One full replacement document for the ordering-trial stream."""

    campaign: str
    state: str
    effective_at: int
    salt: str
    modulus: int
    arms: tuple[OrderingArm, ...]
    hint_field: str = 'experiment'

    @property
    def running(self):
        return self.state == 'running'

    @classmethod
    def read(cls, raw):
        form = as_object(raw, 'experiment document')
        effective_raw = first_value(form, ('effective_at', 'at', 'issued_at'))
        if effective_raw is None:
            raise Problem('invalid_experiment', 'effective_at is required')
        effective_at = whole(effective_raw, 'effective_at')
        campaign = optional_text(form, ('campaign', 'name', 'experiment', 'key', 'code', 'id'),
                                 default='ordering-trial', bound=120)
        state_raw = first_value(form, ('state', 'status', 'enabled'))
        if isinstance(state_raw, bool):
            state = 'running' if state_raw else 'stopped'
        elif state_raw is None:
            state = 'running'
        else:
            token = str(state_raw).strip().lower()
            if token in STOPPED_STATES:
                state = 'stopped'
            elif token in RUNNING_STATES:
                state = 'running'
            else:
                raise Problem('invalid_experiment_state', str(state_raw))
        salt = optional_text(form, ('salt', 'hash_salt', 'seed'), default=campaign, bound=200)
        modulus_raw = first_value(form, ('modulus', 'bucket_mod', 'buckets', 'bucket_count'))
        modulus = whole(modulus_raw, 'modulus', low=2, high=1_000_000) if modulus_raw is not None else 100
        targets = as_object(first_value(form, ('targets', 'target')), 'program targets') \
            if first_value(form, ('targets', 'target')) is not None else {}
        program_targets = {
            'districts': text_list(first_value(form, ('districts', 'target_districts'),
                                               default=targets.get('districts', targets.get('district'))),
                                   'program target districts'),
            'categories': text_list(first_value(form, ('categories', 'target_categories'),
                                                default=targets.get('categories', targets.get('category'))),
                                    'program target categories'),
        }
        group_rows = first_value(form, ('groups', 'arms', 'cohorts', 'variants', 'rules', 'assignments'))
        arms = []
        if group_rows is not None:
            for index, row in enumerate(many(group_rows, 'groups', 64)):
                arms.append(OrderingArm.read(row, effective_at, index, program_targets))
        elif any(name in form for name in ('version', 'rule_version', 'strategy', 'order')):
            # A single rule document describes the trial arm; the production
            # current arm is implicit so the comparison always has a control.
            trial_row = {name: form[name] for name in
                         ('version', 'rule_version', 'strategy', 'order', 'weight', 'traffic',
                          'opens', 'closes', 'per_group', 'attribute', 'group_by', 'salt',
                          'districts', 'categories', 'targets', 'group', 'name', 'variant') if name in form}
            trial_row.setdefault('group', 'trial')
            arms.append(OrderingArm.read(trial_row, effective_at, 0, program_targets))
            arms.insert(0, OrderingArm(CURRENT, CURRENT, CURRENT, 'current', 1, effective_at, None))
        if state == 'running' and not arms:
            raise Problem('experiment_groups_required', 'a running trial needs at least one group or rule')
        if any(arm.weight > 0 for arm in arms) is False and state == 'running':
            raise Problem('experiment_zero_weight', 'at least one group must carry traffic')
        return cls(campaign=campaign, state=state, effective_at=effective_at, salt=salt,
                   modulus=modulus, arms=tuple(arms))

    def document(self):
        return {'campaign': self.campaign, 'state': self.state, 'effective_at': self.effective_at,
                'salt': self.salt, 'modulus': self.modulus,
                'groups': [arm.document() for arm in self.arms]}

    def arm_for_hint(self, hint, at, demand):
        token = str(hint).strip()
        if not token:
            return None
        lowered = token.lower()
        for arm in self.arms:
            candidates = {arm.group, arm.version, arm.variant}
            if arm.salt:
                candidates.add(arm.salt)
            if token in candidates or lowered in {c.lower() for c in candidates if c}:
                if arm.open_at(at) and arm.matches_demand(demand):
                    return arm
        if lowered == self.campaign.lower():
            return None  # naming the campaign itself does not force an arm
        return None


def stable_bucket(salt, subscriber, modulus):
    digest = sha256(f'{salt}\x1f{subscriber}'.encode('utf-8')).hexdigest()
    return int(digest[:16], 16) % modulus


def select_arm(program, subscriber, demand, at, hint=None):
    """Adjudicate the arm for one subscription at business time ``at``.

    Returns ``(arm, bucket)``; ``arm`` is ``None`` when the program is absent,
    stopped or no open arm matches, in which case the caller uses the
    production current ordering.  Weighted arms partition the deterministic
    bucket space with integer boundaries, so the same subscription is always
    ruled to the same arm under the same edition.
    """
    if not program.running:
        return None, None
    if hint:
        forced = program.arm_for_hint(hint, at, demand)
        if forced is not None:
            return forced, stable_bucket(program.salt or forced.salt or program.campaign, subscriber, program.modulus)
    eligible = [arm for arm in program.arms if arm.weight > 0 and arm.open_at(at) and arm.matches_demand(demand)]
    if not eligible:
        return None, None
    bucket = stable_bucket(program.salt, subscriber, program.modulus)
    total = sum(arm.weight for arm in eligible)
    cursor = 0
    boundary = 0
    for arm in eligible:
        boundary = cursor + arm.weight * program.modulus // total
        if bucket < boundary:
            return arm, bucket
        cursor += arm.weight
    return eligible[-1], bucket
