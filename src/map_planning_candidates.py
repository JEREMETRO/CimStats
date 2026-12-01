"""Selection metrics of the Modifier timetable search."""
from __future__ import annotations

from math import fsum, isfinite
from typing import NamedTuple


MAX_COST = (1 << 64) - 1
TICKS_PER_MINUTE = 600_000_000


class TransitAlternative(NamedTuple):
    path: object
    cost: int
    arrival_ticks: int
    choice_weight: float | None
    pool_probability: float
    candidate_count: int | None
    invalid_candidate_count: int
    step_times: tuple[dict, ...] = ()
    choice_version: int = 1
    candidate_percent: int = 10
    geometry_adjusted: bool = False
    sampled_metrics: tuple[dict, ...] = ()
    delivered_metrics: dict | None = None


def inspect_sample_metrics(path, values):
    columns = ('pool_probability', 'ride_minutes', 'walk_minutes', 'wait_minutes',
               'fare_quality_minutes', 'transfer_penalty_minutes', 'boardings',
               'fare_groups', 'door_minutes', 'cost', 'taste_code')
    values = tuple(map(float, values))
    if len(values) != len(columns) or any(not isfinite(value) or value < 0 for value in values):
        raise ValueError('Invalid Modifier choice metrics')
    metrics = dict(zip(columns, values))
    if not 0 < metrics['pool_probability'] <= 1.0 + 1e-12:
        raise ValueError('Invalid Modifier full-pool probability')
    for key in ('boardings', 'fare_groups', 'taste_code'):
        if not metrics[key].is_integer():
            raise ValueError('Invalid Modifier boarding or passenger type')
        metrics[key] = int(metrics[key])
    if metrics['taste_code'] not in range(4):
        raise ValueError('Invalid Modifier passenger type')
    metrics['path'] = path
    return metrics


def combine_inspected_choices(choices, pool_complete, invalid_count):
    """Sum returned sampled probabilities only for identical delivered paths."""
    paths = {}
    for key, choice in choices:
        if key in paths:
            previous = paths[key]
            samples = previous.sampled_metrics + choice.sampled_metrics
            choice = previous._replace(pool_probability=fsum(sample['pool_probability'] for sample in samples),
                                       geometry_adjusted=previous.geometry_adjusted or choice.geometry_adjusted,
                                       sampled_metrics=samples)
        paths[key] = choice
    ordered = sorted(paths.items(), key=lambda item: (-item[1].pool_probability, item[1].arrival_ticks,
                                                       item[1].cost, item[0]))
    return tuple(choice._replace(candidate_count=len(paths) if pool_complete else None,
                                 invalid_candidate_count=invalid_count)
                 for _, choice in ordered)
