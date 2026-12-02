"""Coordinate two passive arms around a proven, shared control node.

This is a drawing relation, not a new functional circuit label. The two
control hosts and each arm's own conduction endpoint supply the evidence;
common power, model names or mere proximity never establish a relation.
"""
from collections import defaultdict
from copy import deepcopy
from itertools import product
from time import perf_counter

from .plan import ACTIVE, CHANNELS
from .placement import _geometry, _translated, _point_exit, _approach_paths, snap
from ..passive_embedding.passive_embedding import VECTORS
from ...routing.routing_rules import EPS, build_scene, check_deadline, canonical_topology, analyze_routes
from ...routing.orthogonal_router import RoutingFailure

VERSION = 'shared-control-passive-arms-v1'


def discover(plan, comps):
    """Two separate arms, each tied to one of the common-control hosts."""
    parts = {c['id']: c for c in comps}
    grouped = defaultdict(list)
    for group in plan['groups']:
        if group['role'] != 'bridge':
            continue
        for net in group['ends']:
            terminals = group['anchors'][net]
            if (len(terminals) == 2 and len({n for n, _ in terminals}) == 2
                    and all(parts[n]['symbol'] in ACTIVE and p in ('G', 'B') for n, p in terminals)
                    and len({parts[n]['symbol'] for n, _ in terminals}) == 1):
                other = next(n for n in group['ends'] if n != net)
                hosts = {n for n, _ in terminals}
                assigned = [(n, p) for n, p in group['anchors'][other]
                            if n in hosts and p in CHANNELS[parts[n]['symbol']]]
                if len(assigned) == 1:
                    grouped[net].append((group, other, assigned[0], terminals))
    relations, skipped = [], []
    for net, items in grouped.items():
        if len(items) != 2 or len({i[2][0] for i in items}) != 2 or len({i[1] for i in items}) != 2:
            skipped.append(dict(net=net, reason='ambiguous_or_incomplete_two_arm_node'))
            continue
        relations.append(dict(net=net, controls=deepcopy(items[0][3]),
            arms=[dict(group=i[0]['id'], outer_net=i[1], host=list(i[2])) for i in items],
            evidence='two_control_hosts_with_distinct_own_conduction_arms'))
    counts = defaultdict(int)
    for relation in relations:
        for arm in relation['arms']:
            counts[arm['group']] += 1
    result = []
    for relation in relations:
        if any(counts[a['group']] > 1 for a in relation['arms']):
            skipped.append(dict(net=relation['net'], reason='shared_arm_ownership'))
        else:
            result.append(relation)
    return result, skipped


def _junction_error(frame, groups, relation):
    points = [frame.passive_module_guides[a['group']]['ports'][
        groups[a['group']]['ends'].index(relation['net'])] for a in relation['arms']]
    return sum(abs(points[0][k]-points[1][k]) for k in (0, 1))


def _joint_score(par, frame, comps, nets, index, groups, ids, options, channels, deadline):
    """Count the shared bus once and treat both arms as one access proposal."""
    from .terminal_slots import _interface_risk, _channel_risk
    from .module_connections import guide_routes
    scene = build_scene(par, nets, frame, index, options=options, deadline=deadline)
    routes = defaultdict(list)
    own = {index[n] for gid in ids for n in groups[gid]['members']}
    for gid in ids:
        for net, segments in frame.passive_module_guides[gid]['routes'].items():
            if net not in scene.power_nets:
                routes[net].extend(segments)
    length = bends = 0
    for segments in routes.values():
        topology = canonical_topology(segments, deadline=deadline)
        length += sum(abs(a[0]-b[0])+abs(a[1]-b[1]) for a, b in topology['runs'])
        for point, neighbors in topology['adjacency'].items():
            if len(neighbors) == 2:
                a, b = tuple(neighbors)
                bends += (a[0] == point[0]) != (b[0] == point[0])
    extension = 0.
    for net in {n for gid in ids for n in groups[gid]['ends']} - scene.power_nets:
        hosts = {frame.pin_world(index[n], p) for gid in ids for n, p in groups[gid]['anchors'].get(net, ())}
        guests = {frame.pin_world(index[n], p) for gid in ids for n, p in groups[gid]['boundary_ports'].get(net, ())}
        if hosts:
            hpwl = lambda points: sum(max(p[k] for p in points)-min(p[k] for p in points) for k in (0, 1))
            extension += hpwl(hosts | guests)-hpwl(hosts)
    for net, segments in scene.fixed_segments.items():
        if net not in scene.power_nets:
            routes[net].extend(segments)
    for net, segments in guide_routes(frame, scene, internal_only=True).items():
        routes[net].extend(segments)
    audit = analyze_routes(list(routes.items()), scene, deadline=deadline)
    bodies = [rect for i, rect in scene.body_rects if i in own]
    stubs = [(net, p.point, p.escape) for net, pins in scene.pins.items() for p in pins if p.component in own]
    return dict(estimated_cost=length+extension+options.bend_cost*bends+options.crossing_cost*audit['crossings'],
        interface_access_risks=_interface_risk(scene, own, stubs, options),
        estimated_channel_obstructions=_channel_risk(channels, bodies, stubs, options.cross_clearance))


def proposals(par, frame, comps, index, groups, relation, options, deadline):
    controls = sorted(relation['controls'], key=lambda t: frame.pin_world(index[t[0]], t[1]))
    points = [frame.pin_world(index[n], p) for n, p in controls]
    if (abs(points[0][1]-points[1][1]) > EPS
            or [frame.pin_dir(index[n], p) for n, p in controls] != ['east', 'west']):
        return
    arms = sorted(relation['arms'], key=lambda a: frame.pin_world(index[a['host'][0]], a['host'][1]))
    directions = [VECTORS[frame.pin_dir(index[a['host'][0]], a['host'][1])] for a in arms]
    if directions[0] != directions[1] or directions[0][0]:
        return
    sign = directions[0][1]
    host_exits = [_point_exit(par, frame, index, a['host'], options) for a in arms]
    center = snap((points[0][0]+points[1][0])/2, options.grid_step)
    first = (max if sign > 0 else min)(p[1] for p in host_exits)
    # Real port coordinates define the common lane. The extra positions leave
    # room when an existing fixed exit occupies its closest quiet space.
    for y in (first, first+sign*options.cross_clearance, first+sign*2*options.cross_clearance):
        check_deadline(deadline, 'junction_module_positions')
        hub = (center, snap(y, options.grid_step))
        state = frame
        outer_choices = []
        for number, arm in enumerate(arms):
            group = deepcopy(groups[arm['group']])
            saved = frame.passive_module_guides[group['id']].get('spacing', {})
            group.update(spacing_policy=saved.get('policy', 'compact'), extra_keepout=saved.get('extra_keepout', 0))
            end = group['ends'].index(relation['net'])
            outward = (-1 if number == 0 else 1, 0)
            vector = outward if end == 0 else tuple(-v for v in outward)
            try:
                geometry = _geometry(par, state, comps, index, group, vector, options)
            except ValueError as error:
                if str(error) != 'A passive module has no compatible legal orientation':
                    raise
                return
            target = tuple(hub[k]-geometry[6]['ports'][end][k] for k in (0, 1))
            state = _translated(state, geometry, target, options.grid_step)
            guide = state.passive_module_guides[group['id']]
            # Connect the shared node to both real control exits; no virtual
            # electrical port or shorted net is introduced by the hub.
            for terminal in controls:
                path = _approach_paths(par, state, index, terminal, hub, options)[0]
                guide['routes'].setdefault(relation['net'], []).extend((a, b) for a, b in path if a != b)
            port = guide['ports'][1-end]
            choices = []
            terminals = sorted(group['anchors'][arm['outer_net']],
                key=lambda t: sum(abs(_point_exit(par, state, index, t, options)[k]-port[k]) for k in (0, 1)))
            for terminal in terminals[:2]:
                choices.extend(_approach_paths(par, state, index, terminal, port, options))
            outer_choices.append((group['id'], arm['outer_net'], choices))
        for paths in product(*(entry[2] for entry in outer_choices)):
            check_deadline(deadline, 'junction_module_positions')
            trial = deepcopy(state)
            for (gid, net, _), path in zip(outer_choices, paths):
                trial.passive_module_guides[gid]['routes'].setdefault(net, []).extend((a, b) for a, b in path if a != b)
            yield trial


def refine_junctions(par, frame, comps, nets, index, plan, options, *, deadline, max_trials=16):
    """Keep the active frame and an independently checked complete incumbent."""
    from .terminal_slots import _channels
    from .placement import _guest_guards
    from .module_connections import check_guides
    from ..preflight.placement_preflight import _static_faults
    started = perf_counter()
    relations, skipped = discover(plan, comps)
    report = dict(version=VERSION, relations=relations, skipped=skipped, trials=0,
                  applied=False, actions=[], rejections={}, examples=[],
                  repeated_static_rejections_skipped=0,
                  preserved_active_frame=True, stop_reason='no_improvement')
    current = frame
    groups = {g['id']: g for g in plan['groups']}
    coupled = {gid for f in plan['families'] for gid in f['groups']}
    fixed = set(getattr(frame, 'fixed', ())) | set(getattr(frame, 'fixed_cells', {}))
    accepted = set()
    pending = None
    def commit(saved):
        nonlocal current
        relation, ids, own, before_error, before, best, best_key, best_metrics = saved
        report['actions'].append(dict(net=relation['net'], groups=sorted(ids),
            before_error=before_error, after_error=best_key[0], before=before, after=best_metrics,
            positions={comps[i]['id']: list(best.pos_of(i)) for i in sorted(own)}))
        current = best
        report['applied'] = True
        accepted.update(ids)
    def reject(reason, detail=None):
        report['rejections'][reason] = report['rejections'].get(reason, 0)+1
        if detail is not None and len(report['examples']) < 6:
            report['examples'].append(dict(reason=reason, detail=detail))
    try:
        for relation in sorted(relations, key=lambda r: sorted(current.pin_world(index[n], p) for n, p in r['controls'])):
            pending = None
            check_deadline(deadline, 'junction_module_refinement')
            ids = {a['group'] for a in relation['arms']}
            own = {index[n] for gid in ids for n in groups[gid]['members']}
            if ids & coupled or any(i in fixed or comps[i]['id'] in fixed for i in own):
                report['skipped'].append(dict(net=relation['net'], reason='fixed_or_coupled_module'))
                continue
            before_error = _junction_error(current, groups, relation)
            if before_error <= EPS:
                continue
            scene = build_scene(par, nets, current, index, options=options, deadline=deadline)
            channels = _channels(scene, current.layout_guest_ids)
            def score(trial):
                return _joint_score(par, trial, comps, nets, index, groups, ids, options, channels, deadline)
            before = score(current)
            best, best_key, best_metrics = current, None, before
            seen = set()
            rejected_positions = set()
            for trial in proposals(par, current, comps, index, groups, relation, options, deadline):
                check_deadline(deadline, 'junction_module_refinement')
                if report['trials'] >= max_trials:
                    report['stop_reason'] = 'trial_budget'
                    break
                identity = repr({gid: trial.passive_module_guides[gid] for gid in sorted(ids)})
                if identity in seen:
                    continue
                seen.add(identity)
                positions = tuple((trial.pos_of(i), trial.orient[i]) for i in sorted(own))
                if positions in rejected_positions:
                    report['repeated_static_rejections_skipped'] += 1
                    continue
                report['trials'] += 1
                if any(current.pos_of(i) != trial.pos_of(i) or current.orient[i] != trial.orient[i]
                       for i in range(len(comps)) if i not in own):
                    raise AssertionError('Junction placement changed a non-member')
                if not _guest_guards(par, trial, comps, index, plan['groups']):
                    reject('active_leaf_guard')
                    continue
                faults = _static_faults(par, trial, nets, index, options, deadline)
                if faults['count'] or faults['hard']:
                    rejected_positions.add(positions)
                    reject('static_geometry', faults['violations'][:2])
                    continue
                violations = check_guides(par, trial, nets, index, options, deadline)
                if violations:
                    reject('module_guides', violations[:2])
                    continue
                after = score(trial)
                if any(after[k] > before[k]+EPS for k in before):
                    reject('estimated_quality', dict(before=before, after=after))
                    continue
                key = (_junction_error(trial, groups, relation), after['estimated_cost'])
                if key[0] < before_error-EPS and (best_key is None or key < best_key):
                    best, best_key, best_metrics = trial, key, after
                    pending = (relation, ids, own, before_error, before, best, best_key, best_metrics)
            if best is not current:
                commit(pending)
                pending = None
            if report['trials'] >= max_trials:
                report['stop_reason'] = 'trial_budget'
                break
    except RoutingFailure as error:
        if error.diagnostics.get('reason') != 'quality_time_budget':
            raise
        if pending is not None:
            commit(pending)
        report['stop_reason'] = 'time_budget'
    report['protected_groups'] = sorted(accepted)
    if report['stop_reason'] == 'no_improvement' and report['applied']:
        report['stop_reason'] = 'improved'
    report['elapsed_seconds'] = round(perf_counter()-started, 6)
    return current, report
