"""Port-hosted passive modules for black-box amplifiers.

An amplifier is a three-port host, not a transistor conduction layer. This
bounded, post-SA pass only moves unambiguously owned passive guests; it never
changes host cells, axes, orientations, net identities, or routing rules.
"""
from copy import deepcopy
from math import isfinite
from time import perf_counter

from netlist2schematic.plugins.attachment.attachment_physical import body_rect
from netlist2schematic.plugins.passive_embedding.passive_embedding import VECTORS
from netlist2schematic.plugins.preflight.placement_preflight import _static_faults, _wire_estimate
from netlist2schematic.routing.orthogonal_router import RoutingFailure
from netlist2schematic.routing.routing_rules import check_deadline

from .module_connections import check_guides
from .placement import _geometry, _guest_guards, _point_exit, _translated
from .plan import PASSIVE

VERSION = 'opamp-port-modules-v1'


def discover(plan, comps, index):
    """Require two ports of the same amp, or a single unique terminal host.

    Shared bias/supply nets and links between different amplifiers do not
    establish local feedback ownership. Ambiguous modules remain unchanged.
    """
    found, skipped = [], []
    fixed_families = {g for family in plan.get('families', ()) for g in family['groups']}
    for group in plan.get('groups', ()):
        anchors = [(net, tuple(t)) for net in group['ends'] for t in group['anchors'][net]]
        if not any(comps[index[n]]['symbol'] == 'opamp' for _, (n, p) in anchors):
            continue
        reason = None
        relation = None
        if group['id'] in fixed_families:
            reason = 'coupled_family_preserved'
        elif any(comps[index[n]]['symbol'] not in PASSIVE for n in group['members']):
            reason = 'source_module_preserved'
        elif (all(len(group['anchors'][n]) == 1 for n in group['ends'])
              and len(anchors) == 2 and anchors[0][1][0] == anchors[1][1][0]
              and comps[index[anchors[0][1][0]]]['symbol'] == 'opamp'
              and {p for _, (_, p) in anchors} in ({'OUT', 'IN+'}, {'OUT', 'IN-'})):
            relation = dict(kind='feedback', host=anchors[0][1][0],
                            terminals=[list(t) for _, t in anchors],
                            evidence='same_amplifier_output_and_input')
        elif (len(anchors) == 1 and group['role'] == 'port_extension'
              and comps[index[anchors[0][1][0]]]['symbol'] == 'opamp'):
            relation = dict(kind='terminal', host=anchors[0][1][0], net=anchors[0][0],
                            terminals=[list(anchors[0][1])], evidence='unique_amplifier_port')
        else:
            reason = 'no_unique_local_port_ownership'
        if relation is None:
            skipped.append(dict(group=group['id'], reason=reason))
        else:
            found.append(dict(group=group, **relation))
    # Separate loops sharing a host port need coordinated lane allocation.
    # Moving them independently can swap their access sides and increase
    # crossings, despite a smaller pin bounding box. A reducible parallel
    # module is already one group and retains its complete local wiring.
    loops = [r for r in found if r['kind'] == 'feedback']
    shared = {r['group']['id'] for r in loops for other in loops if r is not other
              and set(map(tuple, r['terminals'])) & set(map(tuple, other['terminals']))}
    skipped.extend(dict(group=gid, reason='shared_feedback_port_requires_joint_plan') for gid in sorted(shared))
    return [r for r in found if r['group']['id'] not in shared], skipped


def _frame(relation, placement, index):
    group = relation['group']
    host = index[relation['host']]
    if relation['kind'] == 'terminal':
        terminal = relation['terminals'][0]
        outward = VECTORS[placement.pin_dir(host, terminal[1])]
        vector = outward if relation['net'] == group['ends'][0] else tuple(-v for v in outward)
    else:
        points = [placement.pin_world(index[n], p) for n, p in relation['terminals']]
        output = next(t for t in relation['terminals'] if t[1] == 'OUT')
        axis = 0 if VECTORS[placement.pin_dir(host, output[1])][0] else 1
        if abs(points[1][axis]-points[0][axis]) < 1e-8:
            return None
        vector = tuple((1 if points[1][axis] > points[0][axis] else -1) if k == axis else 0
                       for k in (0, 1))
    return vector, 0 if vector[0] else 1


def _metrics(par, placement, nets, index, relation):
    vector, axis = _frame(relation, placement, index)
    group = relation['group']
    boundaries = [[placement.pin_world(index[n], p) for n, p in group['boundary_ports'][net]]
                  for net in group['ends']]
    directions = 0
    for end, net in enumerate(group['ends']):
        expected = tuple(v if end else -v for v in vector)
        directions += sum(VECTORS[placement.pin_dir(index[n], p)] != expected
                          for n, p in group['boundary_ports'][net])
    # Parallel endpoints share a bus; a one-ended module shares the actual
    # host pin's transverse coordinate, not the host symbol's centre.
    alignment = sum(max(p[axis] for p in side)-min(p[axis] for p in side) for side in boundaries)
    if relation['kind'] == 'terminal':
        side = boundaries[group['ends'].index(relation['net'])]
        point = placement.pin_world(index[relation['host']], relation['terminals'][0][1])
        alignment += abs(sum(p[1-axis] for p in side)/len(side)-point[1-axis])
        outward = VECTORS[placement.pin_dir(index[relation['host']], relation['terminals'][0][1])]
        alignment += max(0., -(sum(p[axis] for p in side)/len(side)-point[axis])*outward[axis])
    length = _wire_estimate(placement, nets, index, par)
    return dict(direction_errors=directions, alignment_error=round(alignment, 8), estimated_wirelength=length)


def _key(metrics):
    return metrics['direction_errors'], metrics['alignment_error'], metrics['estimated_wirelength']


def _poses(par, frame, comps, index, relation, options):
    group = relation['group']
    vector, axis = _frame(relation, frame, index)
    cross = 1-axis
    try:
        geometry = _geometry(par, frame, comps, index, group, vector, options)
    except ValueError as error:
        if str(error) != 'A passive module has no compatible legal orientation':
            raise
        return
    envelope = geometry[5]
    host = index[relation['host']]
    gap = 2*options.halo+options.grid_step
    if relation['kind'] == 'feedback':
        points = [frame.pin_world(index[n], p) for n, p in relation['terminals']]
        along = sum(p[axis] for p in points)/2-(envelope[axis]+envelope[axis+2])/2
        inp = next(t for t in relation['terminals'] if t[1] != 'OUT')
        side = -1 if frame.pin_world(host, inp[1])[cross] < frame.pos_of(host)[cross] else 1
        box = body_rect(par, frame, host)
        # Input-side loop first. Try the opposite side and a few clear lanes
        # only when needed; no new rows, columns, or host moves are introduced.
        for extra in (0., options.cross_clearance, 2*options.cross_clearance):
            for sign in (side, -side):
                target = [0., 0.]
                target[axis] = along
                target[cross] = (box[cross]-gap-extra-envelope[cross+2] if sign < 0 else
                                 box[cross+2]+gap+extra-envelope[cross])
                yield _translated(frame, geometry, target, options.grid_step)
    else:
        terminal = relation['terminals'][0]
        point = frame.pin_world(host, terminal[1])
        exit_point = _point_exit(par, frame, index, terminal, options)
        outward = VECTORS[frame.pin_dir(host, terminal[1])]
        side = group['ends'].index(relation['net'])
        local_port = geometry[6]['ports'][side]
        actual = [frame.pin_world(index[n], p) for n, p in group['boundary_ports'][relation['net']]]
        old_distance = (sum(p[axis] for p in actual)/len(actual)-point[axis])*outward[axis]
        minimum = abs(exit_point[axis]-point[axis])+options.cross_clearance+options.grid_step
        for distance in dict.fromkeys((max(old_distance, minimum), minimum, minimum+options.cross_clearance)):
            target = [point[k]-local_port[k]+outward[k]*distance for k in (0, 1)]
            yield _translated(frame, geometry, target, options.grid_step)


def refine_opamp_modules(par, placement, comps, nets, index, plan, options, *,
                         deadline=None, seconds=1., max_trials=128):
    """Return only validated improvements, sharing the caller's local budget."""
    if (type(seconds) not in (int, float) or not isfinite(seconds) or seconds < 0
            or type(max_trials) is not int or max_trials < 0):
        raise ValueError('Invalid opamp module refinement budget')
    if deadline is not None and (type(deadline) not in (int, float) or not isfinite(deadline)):
        raise ValueError('Invalid opamp module refinement deadline')
    started = perf_counter()
    stop = min(deadline, started+seconds) if deadline is not None else started+seconds
    report = dict(version=VERSION, applied=False, trials=0, actions=[], modules=[], skipped=[],
                  stop_reason='no_supported_opamp_module', hpwl_ratio_limit=1.15,
                  shared_local_budget=True, active_frame_preserved=True,
                  measurement_stage='before_final_routing')
    relations, report['skipped'] = discover(plan, comps, index)
    report['eligible_count'] = len(relations)
    current = placement
    fixed = set(getattr(placement, 'fixed', ())) | set(getattr(placement, 'fixed_cells', {}))
    original_estimate = _wire_estimate(placement, nets, index, par) if relations else 0.
    try:
        # Terminal pin alignment first prevents a loop module from blocking
        # an otherwise straight input extension. Ties use geometry, not IDs.
        ordered = sorted(relations, key=lambda r: (r['kind'] != 'terminal',
            tuple(current.pin_world(index[n], p) for n, p in r['terminals'])))
        for relation in ordered:
            group = relation['group']
            if any(n in fixed or index[n] in fixed for n in group['members']):
                report['skipped'].append(dict(group=group['id'], reason='fixed_guest'))
                continue
            if _frame(relation, current, index) is None:
                report['skipped'].append(dict(group=group['id'], reason='ambiguous_port_axis'))
                continue
            check_deadline(stop, 'opamp_module_refinement')
            before = _metrics(par, current, nets, index, relation)
            row = dict(group=group['id'], kind=relation['kind'], host=relation['host'],
                       evidence=relation['evidence'], terminals=relation['terminals'],
                       members=list(group['members']), before=before, after=before,
                       trials=0, accepted=False, rejections={})
            report['modules'].append(row)
            base = deepcopy(current)
            if not hasattr(base, 'passive_local_offsets'):
                base.passive_local_offsets = [[0., 0.] for _ in comps]
            # Use the same pin-preserving passive rotations as ordinary
            # inserted modules. The old mixed-grid SA only offered two
            # equivalent-looking R/C/L orientations and can reverse their
            # named ports relative to the amplifier.
            base.terminal_orientation_ids = set(getattr(base, 'terminal_orientation_ids', ()))
            base.terminal_orientation_ids.update(index[n] for n in group['members'])
            seen = set()
            for trial in _poses(par, base, comps, index, relation, options):
                check_deadline(stop, 'opamp_module_refinement')
                if report['trials'] >= max_trials:
                    report['stop_reason'] = 'trial_budget'
                    break
                identity = tuple((trial.pos_of(index[n]), trial.orient[index[n]]) for n in group['members'])
                if identity in seen:
                    continue
                seen.add(identity)
                report['trials'] += 1
                row['trials'] += 1
                metrics = _metrics(par, trial, nets, index, relation)
                reason = None
                if metrics['estimated_wirelength'] > 1.15*original_estimate+1e-8:
                    reason = 'estimated_length_guard'
                elif _key(metrics) >= _key(row['after']):
                    reason = 'no_port_organization_improvement'
                elif not _guest_guards(par, trial, comps, index, [group]):
                    reason = 'active_leaf_guard'
                else:
                    faults = _static_faults(par, trial, nets, index, options, stop)
                    if faults['count'] or faults['hard']:
                        reason = 'static_geometry'
                    elif check_guides(par, trial, nets, index, options, stop):
                        reason = 'module_geometry'
                if reason:
                    row['rejections'][reason] = row['rejections'].get(reason, 0)+1
                    continue
                # Validation is transactional: a deadline raised above can
                # never install an unchecked partial candidate.
                check_deadline(stop, 'opamp_module_commit')
                current = trial
                row['accepted'] = report['applied'] = True
                row['after'] = metrics
            if row['trials'] == 0 and report['stop_reason'] != 'trial_budget':
                row['skip_reason'] = 'no_compatible_legal_template'
            if report['stop_reason'] == 'trial_budget':
                break
        else:
            if relations:
                report['stop_reason'] = 'completed'
    except RoutingFailure as error:
        if error.diagnostics.get('reason') != 'quality_time_budget':
            raise
        report['stop_reason'] = 'time_budget'
    report['actions'] = [dict(group=row['group'], kind=row['kind'], members=row['members'],
        host=row['host'], positions={n:list(current.pos_of(index[n])) for n in row['members']})
        for row in report['modules'] if row['accepted']]
    report['elapsed_seconds'] = perf_counter()-started
    return current, report
