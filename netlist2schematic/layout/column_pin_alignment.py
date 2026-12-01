"""Align real conduction pins inside already chosen display columns.

This finalizer consumes the column planner's evidence. It neither discovers
new functional pairs nor changes rows, columns, orientations or routing rules.
An entire connected stack moves transactionally, so correcting a MOS/BJT join
cannot undo an aligned join above it. Passive modules are inserted afterwards.
"""
from collections import defaultdict, deque
from copy import deepcopy
from math import isfinite
from statistics import median
from time import perf_counter

from netlist2schematic.layout.series_alignment import _fixed_ids
from netlist2schematic.plugins.layout_shared.branch_alignment import _bounds, _grid_offset, _hpwl
from netlist2schematic.recognition.transistor_topology import CHANNELS
from netlist2schematic.routing.orthogonal_router import RoutingFailure
from netlist2schematic.routing.routing_rules import RoutingOptions

VERSION = 'column-real-pin-alignment-v1'
EPS = 1e-8
HPWL_RATIO = 1.15


def relations_for(placement, comps, index, plan):
    """Use only resolved, facing conduction ports in the same logical column."""
    relations, skipped, seen = [], [], set()
    for edge in plan.get('edges', plan.get('continuation_edges', ())):
        a, b = edge['a'], edge['b']
        if a not in index or b not in index:
            continue
        ia, ib = index[a], index[b]
        pa, pb = edge['pin_a'], edge['pin_b']
        reason = None
        if (pa not in CHANNELS.get(comps[ia]['symbol'], ()) or
                pb not in CHANNELS.get(comps[ib]['symbol'], ())):
            reason = 'not_conduction_ports'
        elif placement.cell_of[ia][0] >= placement.cell_of[ib][0]:
            reason = 'display_order_conflict'
        elif placement.cell_of[ia][1] != placement.cell_of[ib][1]:
            reason = 'different_display_columns'
        elif (placement.pin_dir(ia, pa), placement.pin_dir(ib, pb)) != ('south', 'north'):
            reason = 'ports_not_facing'
        else:
            nodes = [comps[ia]['nodes'][pa], comps[ib]['nodes'][pb]]
            expected = edge.get('endpoint_nets') if edge.get('via') else [edge.get('net')]*2
            if nodes != expected:
                reason = 'port_connection_mismatch'
        if reason:
            skipped.append(dict(a=a, b=b, reason=reason))
            continue
        identity = (a, pa, b, pb)
        if identity not in seen:
            seen.add(identity)
            relations.append(deepcopy(edge))
    relations.sort(key=lambda e: (placement.cell_of[index[e['a']]],
                                   placement.cell_of[index[e['b']]], e['pin_a'], e['pin_b']))
    return relations, skipped


def measure(placement, index, relations):
    details = []
    for edge in relations:
        a = placement.pin_world(index[edge['a']], edge['pin_a'])
        b = placement.pin_world(index[edge['b']], edge['pin_b'])
        details.append(dict(edge, upper_point=list(a), lower_point=list(b),
                            horizontal_error=abs(a[0]-b[0])))
    return dict(relation_count=len(details), misaligned=sum(r['horizontal_error'] > EPS for r in details),
                horizontal_error=sum(r['horizontal_error'] for r in details), relations=details)


def _groups(placement, index, relations):
    adjacent = defaultdict(list)
    for edge in relations:
        a, b = index[edge['a']], index[edge['b']]
        difference = (placement.pin_world(a, edge['pin_a'])[0] -
                      placement.pin_world(b, edge['pin_b'])[0])
        adjacent[a].append((b, difference))
        adjacent[b].append((a, -difference))
    seen, groups = set(), []
    order = lambda i: (placement.cell_of[i], placement.pos_of(i))
    for root in sorted(adjacent, key=order):
        if root in seen:
            continue
        potential, queue, consistent = {root: 0.}, deque([root]), True
        while queue:
            a = queue.popleft()
            for b, difference in sorted(adjacent[a], key=lambda item: order(item[0])):
                value = potential[a]+difference
                if b in potential:
                    consistent &= abs(potential[b]-value) <= EPS
                else:
                    potential[b] = value
                    queue.append(b)
        seen.update(potential)
        groups.append((potential, consistent))
    return groups


def _offset_proposals(placement, potential, fixed, step):
    """Solve delta[b]-delta[a] from real pins, then choose one stack translation."""
    ids = sorted(potential, key=lambda i: (placement.cell_of[i], placement.pos_of(i)))
    anchors = {-potential[i] for i in ids if i in fixed}
    if anchors and max(anchors)-min(anchors) > EPS:
        return
    lo = max(_bounds(placement, i)[0]-placement.offset_x[i]-potential[i] for i in ids)
    hi = min(_bounds(placement, i)[1]-placement.offset_x[i]-potential[i] for i in ids)
    if lo > hi+EPS:
        return
    centers = [-potential[i] for i in ids]
    preferred = median(centers)
    candidates = anchors if anchors else {preferred, (min(centers)+max(centers))/2,
                                          min(centers), max(centers), lo, hi}
    seen = set()
    for shift in sorted(candidates, key=lambda v: (abs(v-preferred), abs(v), v)):
        if not lo-EPS <= shift <= hi+EPS:
            continue
        offsets = list(placement.offset_x)
        for i in ids:
            if i not in fixed:
                offsets[i] = _grid_offset(placement, i, offsets[i]+potential[i]+shift, step)
        if any(offsets[i] is None for i in ids):
            continue
        key = tuple(offsets)
        if key not in seen:
            seen.add(key)
            yield offsets


def refine_column_pins(par, placement, comps, nets, index, metadata, options=None, *,
                       plan=None, deadline=None, seconds=1., max_trials=128):
    """Bounded pre-insertion refinement; never routes or changes the SA state."""
    if type(seconds) not in (int, float) or not isfinite(seconds) or seconds < 0:
        raise ValueError('pin alignment seconds must be finite and non-negative')
    if type(max_trials) is not int or max_trials < 0:
        raise ValueError('pin alignment max_trials must be a non-negative integer')
    started = perf_counter()
    stop = min(deadline, started+seconds) if deadline is not None else started+seconds
    options = options or RoutingOptions()
    current = placement
    report = dict(version=VERSION, applied=False, trials=0, actions=[], rejections={},
                  phase='after_column_and_orientation_before_passive_insertion',
                  seconds_limit=seconds, max_trials=max_trials)

    def finish(reason):
        data = deepcopy(metadata)
        report.update(stop_reason=reason, elapsed_seconds=round(perf_counter()-started, 6))
        if 'relations' in report:
            report['current'] = measure(current, index, report['relations'])
        data['layout_pin_alignment'] = deepcopy(report)
        return current, data

    def reject(reason):
        report['rejections'][reason] = report['rejections'].get(reason, 0)+1

    if not all(hasattr(placement, k) for k in ('column_x', 'row_y', 'cell_of', 'orient')):
        return finish('unsupported_placement')
    if getattr(placement, 'power_connections', None) is not None:
        return finish('custom_power_connections')
    if getattr(placement, 'passive_module_guides', None):
        return finish('inserted_modules_locked')
    if perf_counter() >= stop:
        return finish('time_budget')
    if plan is None:
        from netlist2schematic.plugins.columns.column_layout import build_column_plan
        plan = getattr(placement, 'column_plan', None) or build_column_plan(
            par, placement, comps, nets, index, metadata.get('structs', ()))
    relations, skipped = relations_for(placement, comps, index, plan)
    report.update(relations=relations, skipped=skipped, before=measure(placement, index, relations))
    if not report['before']['misaligned']:
        return finish('already_aligned' if relations else 'no_resolved_column_connections')
    if max_trials == 0:
        return finish('trial_limit')
    from netlist2schematic.plugins.preflight.placement_preflight import _static_faults
    from netlist2schematic.plugins.columns.column_layout import preserves_columns
    fixed = _fixed_ids(placement, comps)
    reference_hpwl = _hpwl(par, placement, nets, index)
    report['hpwl_before'] = reference_hpwl

    def safe(trial):
        faults = _static_faults(par, trial, nets, index, options, stop)
        return not faults['count'] and not faults['hard']

    try:
        if not safe(current):
            return finish('unsafe_initial_geometry')
        for _ in range(2):
            changed = False
            groups = _groups(current, index, relations)
            for potential, consistent in groups:
                if not consistent:
                    reject('inconsistent_column_constraints')
                    continue
                if max(potential.values())-min(potential.values()) <= EPS:
                    continue
                before = measure(current, index, relations)
                work = deepcopy(current)
                if not hasattr(work, 'offset_x'):
                    work.offset_x = [0.]*len(comps)
                best = None
                for offsets in _offset_proposals(work, potential, fixed, options.grid_step):
                    if perf_counter() >= stop:
                        return finish('time_budget')
                    if report['trials'] >= max_trials:
                        return finish('trial_limit')
                    report['trials'] += 1
                    trial = deepcopy(work)
                    trial.offset_x = offsets
                    after = measure(trial, index, relations)
                    if (after['horizontal_error'] >= before['horizontal_error']-EPS or
                            any(b['horizontal_error'] > a['horizontal_error']+EPS
                                for a, b in zip(before['relations'], after['relations']))):
                        reject('no_alignment_gain')
                        continue
                    if (not preserves_columns(current, trial, index) or
                            (hasattr(trial, 'blocks_contiguous') and not trial.blocks_contiguous())):
                        reject('structure_guard')
                        continue
                    hpwl = _hpwl(par, trial, nets, index)
                    if hpwl > reference_hpwl*HPWL_RATIO+EPS:
                        reject('wirelength_guard')
                        continue
                    if not safe(trial):
                        reject('static_geometry')
                        continue
                    if perf_counter() >= stop:
                        return finish('time_budget')
                    differences = [abs(offsets[i]-work.offset_x[i]) for i in potential]
                    # Prefer the least physical disturbance. A small HPWL gain
                    # must not drag an already aligned upper stack sideways
                    # when correcting only its last member is sufficient.
                    key = (after['horizontal_error'], sum(differences), max(differences), hpwl)
                    if best is None or key < best[0]:
                        best = key, trial, after, hpwl
                if best is not None:
                    _, trial, after, hpwl = best
                    changes = [dict(device=comps[i]['id'], before=work.offset_x[i], after=trial.offset_x[i])
                               for i in sorted(potential, key=lambda j: current.cell_of[j])
                               if abs(work.offset_x[i]-trial.offset_x[i]) > EPS]
                    report['actions'].append(dict(offsets=changes,
                        error_before=before['horizontal_error'], error_after=after['horizontal_error']))
                    current = trial
                    report.update(applied=True, hpwl_after=hpwl)
                    changed = True
            if not changed or not measure(current, index, relations)['misaligned']:
                break
    except RoutingFailure as exc:
        if exc.diagnostics.get('reason') != 'quality_time_budget':
            raise
        return finish('time_budget')
    return finish('aligned' if not measure(current, index, relations)['misaligned'] else 'no_safe_improvement')
