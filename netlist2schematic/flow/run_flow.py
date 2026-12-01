#!/usr/bin/env python3
"""Run the independent SA flow using read-only Analog Canvas symbols."""
from __future__ import annotations

import argparse
from copy import deepcopy, copy
from dataclasses import asdict
import hashlib
import json
from math import isfinite
import random
from pathlib import Path
import sys
import tempfile
import os
from time import perf_counter

from netlist2schematic.common.sa_common import ROOT, configure_resources, load_local, read_json, resource_root, write_json
from netlist2schematic.rendering.sa_render import render_svg
from netlist2schematic.routing.sa_routing import final_route, validate_final_routes, RoutingValidationError
from netlist2schematic.common.sa_geometry import validate_geometry
from netlist2schematic.common.sa_saved import load_placement, saved_routing_options, is_bus_layout, BUS_ROUTER
from netlist2schematic.routing.orthogonal_router import RoutingFailure

from netlist2schematic.flow.diagram_budget import DiagramBudget, DEFAULT_SECONDS
from netlist2schematic.flow.candidate_pipeline import (
    NORMAL_SECONDS, REPAIR_SECONDS, RESCUE_SECONDS, SPACING_SECONDS)

ROUTING_FAILURES = (RoutingFailure, RoutingValidationError)
DEFAULT_PORT_PREFLIGHT = 'repair'
DEFAULT_COLUMN_LAYOUT = 'auto'
DEFAULT_BRANCH_LAYOUT = 'auto'


def run(path, *, mode='layered', iterations=20000, seed=20261029,
        out_dir=None, cell=None, analog_canvas_root=None, routing_options=None,
        layout_style='structured', quality_seconds=None, candidate_id=None,
        fallback=None, spacing_scale=1.5, spacing_seconds=SPACING_SECONDS, fallback_seconds=60,
        local_rescue=None, rescue_seconds=None, simplify_routes='safe', simplify_seconds=5,
        passive_layout='flexible', symmetry_layout='off', structure_layout='off', structure_phase=3,
        candidate_budget='sequential', port_preflight=DEFAULT_PORT_PREFLIGHT, presentation='legacy', net_labels='off',
        region_layout='off', route_tradeoff='strict', readability_layout='off', readability_phase=5,
        attachment_layout='off', column_layout=None, passive_embedding='off', passive_skeleton=None,
        power_rails='off', formal_output='auto', formal_power_rails='auto', branch_layout=None,
        time_seconds=DEFAULT_SECONDS, repair_seconds=REPAIR_SECONDS):
    budget = DiagramBudget(time_seconds)
    quality_seconds = NORMAL_SECONDS if quality_seconds is None else quality_seconds
    rescue_seconds = RESCUE_SECONDS if rescue_seconds is None else rescue_seconds
    _validate_simplification(simplify_routes, simplify_seconds)
    # Keep room for shared shortening, verified saving, typography and VDD.
    finishing_reserve = (35. if simplify_seconds == 'auto' else max(0., simplify_seconds)+5.)
    finishing_reserve = min(finishing_reserve, time_seconds/3) if time_seconds else finishing_reserve
    _validate_formal_options(formal_output, formal_power_rails)
    if iterations < 0:
        raise ValueError('iterations must be non-negative')
    if layout_style not in ('structured', 'legacy'):
        raise ValueError(f'Unknown layout style: {layout_style}')
    if passive_layout not in ('flexible', 'fixed'):
        raise ValueError('passive_layout must be flexible or fixed')
    if symmetry_layout not in ('auto', 'off'):
        raise ValueError('symmetry_layout must be auto or off')
    if structure_layout not in ('auto', 'off'):
        raise ValueError('structure_layout must be auto or off')
    _validate_region_policy(region_layout, structure_layout, symmetry_layout)
    _validate_readability_policy(readability_layout, readability_phase, region_layout,
                                 structure_layout, symmetry_layout)
    _validate_attachment_policy(attachment_layout, mode=mode, layout_style=layout_style,
        passive_layout=passive_layout, readability=readability_layout, region=region_layout,
        structure=structure_layout, symmetry=symmetry_layout)
    column_layout = _resolve_column_policy(column_layout, mode, layout_style, structure_layout,
                            symmetry_layout, region_layout, readability_layout, attachment_layout)
    branch_layout = _resolve_branch_policy(branch_layout, mode, layout_style, column_layout,
        structure_layout, symmetry_layout, region_layout, readability_layout, attachment_layout)
    _validate_passive_embedding(passive_embedding, mode, layout_style, passive_layout,
        structure_layout, symmetry_layout, region_layout, readability_layout, attachment_layout)
    passive_skeleton = _resolve_skeleton_policy(passive_skeleton, mode, layout_style, passive_layout,
        structure_layout, symmetry_layout, region_layout, readability_layout, attachment_layout, passive_embedding)
    _validate_passive_skeleton(passive_skeleton,mode,layout_style,passive_layout,
        structure_layout,symmetry_layout,region_layout,readability_layout,attachment_layout,passive_embedding)
    if readability_layout == 'auto' and (mode != 'layered' or layout_style != 'structured'
                                         or passive_layout != 'flexible'):
        raise ValueError('readability layout requires structured layered layouts with flexible passives')
    if region_layout == 'auto' and (mode != 'layered' or layout_style != 'structured'):
        raise ValueError('region_layout auto requires structured layered layouts')
    if type(structure_phase) is not int or structure_phase not in (1, 2, 3):
        raise ValueError('structure_phase must be 1, 2 or 3')
    from netlist2schematic.flow.candidate_budget import validate_policy
    validate_policy(candidate_budget)
    if port_preflight not in ('off','repair'):
        raise ValueError('port_preflight must be off or repair')
    if presentation not in ('legacy','clean'):
        raise ValueError('presentation must be legacy or clean')
    if net_labels not in ('off', 'auto'):
        raise ValueError('net_labels must be off or auto')
    if power_rails not in ('off', 'auto'):
        raise ValueError('power_rails must be off or auto')
    if mode not in ('baseline', 'layered'):
        raise ValueError(f'Unknown layout mode: {mode}')
    if candidate_id is not None and (mode != 'layered' or layout_style != 'structured'):
        raise ValueError('candidate_id is available only for structured layered layouts')
    if fallback not in (None, 'auto', 'off', 'only'):
        raise ValueError('fallback must be auto, off or only')
    policy = fallback if fallback is not None else ('off' if candidate_id is not None else 'auto')
    rescue_policy = _rescue_policy(local_rescue, policy == 'auto')
    _validate_rescue_seconds(rescue_seconds)
    _validate_simplification(simplify_routes, simplify_seconds)
    _validate_route_tradeoff(route_tradeoff)
    if policy == 'only' and candidate_id is not None:
        raise ValueError('fallback only cannot be combined with candidate_id')
    for name, value, minimum, inclusive in (
            ('quality_seconds', quality_seconds, 0, False),
            ('repair_seconds', repair_seconds, 0, True),
            ('spacing_scale', spacing_scale, 1, False),
            ('spacing_seconds', spacing_seconds, 0, True),
            ('fallback_seconds', fallback_seconds, 0, False)):
        if type(value) not in (int, float) or not isfinite(value) or (
                value < minimum if inclusive else value <= minimum):
            raise ValueError(f'{name} must be finite and {">=" if inclusive else ">"} {minimum}')
    source = Path(path).expanduser().resolve()
    if not source.is_file():
        raise ValueError(f'Netlist not found: {source}')
    source_hash = hashlib.sha256(source.read_bytes()).hexdigest()
    base = source.stem + ('-' + cell if cell else '')
    label = source.parent.name if source.stem.lower() == 'circuit' else source.stem
    if cell:
        label += '-' + cell
    destination = Path(out_dir).expanduser().resolve() if out_dir else ROOT / 'output' / label
    _, diagnostic_path = _output_targets(base, mode, destination, {source})
    configure_resources(analog_canvas_root)
    par = load_local('place_and_route', 'place-and-route.py')
    validate_geometry(par.GEO_DOC)
    options = routing_options
    if mode == 'baseline' or layout_style == 'legacy':
        from netlist2schematic.routing.routing_rules import RoutingOptions
        options = options or RoutingOptions(crossing_cost=500.0, bend_cost=30.0)
    stages = []
    try:
        if policy == 'only':
            available = budget.allocate('bus_fallback', fallback_seconds, reserve=finishing_reserve)
            if available <= 0:
                raise _time_budget_failure(budget, stages)
            result = _bus_result(source, cell, seed, options, available, stages,
                                 trigger='forced')
        elif (mode == 'layered' and layout_style == 'structured'
              and passive_skeleton == 'auto' and candidate_id is None):
            from netlist2schematic.flow.candidate_pipeline import run_candidates
            def normal_candidate(identifier, seconds):
                return _normal_result(source, par, mode, layout_style, cell, iterations,
                    seed, seconds, identifier, options, passive_layout=passive_layout,
                    symmetry_layout=symmetry_layout, structure_layout=structure_layout,
                    structure_phase=structure_phase, candidate_budget='sequential',
                    port_preflight=port_preflight, region_layout=region_layout,
                    readability_layout=readability_layout, readability_phase=readability_phase,
                    route_tradeoff=route_tradeoff, attachment_layout=attachment_layout,
                    branch_layout=branch_layout, passive_skeleton=passive_skeleton,
                    column_layout=column_layout, simplify_policy='off',
                    capture_failed_candidate=True)
            result = run_candidates(source, par, normal_candidate, budget=budget, stages=stages,
                check_source=lambda: _check_source(source, source_hash), cell=cell, seed=seed,
                options=options, normal_seconds=quality_seconds, repair_seconds=repair_seconds,
                rescue_seconds=rescue_seconds, spacing_seconds=spacing_seconds,
                spacing_scale=spacing_scale, fallback_seconds=fallback_seconds,
                fallback_policy=policy, rescue_policy=rescue_policy,
                finishing_reserve=finishing_reserve, simplify_policy=simplify_routes,
                simplify_seconds=simplify_seconds, route_tradeoff=route_tradeoff,
                branch_layout=branch_layout)
        else:
            started = perf_counter()
            try:
                normal_seconds = budget.allocate('normal', quality_seconds, reserve=finishing_reserve)
                if normal_seconds <= 0:
                    raise _time_budget_failure(budget, stages)
                result = _normal_result(source, par, mode, layout_style, cell, iterations,
                                        seed, normal_seconds, candidate_id, options,
                                        passive_layout=passive_layout, symmetry_layout=symmetry_layout,
                                        structure_layout=structure_layout, structure_phase=structure_phase,
                                        candidate_budget=candidate_budget,port_preflight=port_preflight,
                                        region_layout=region_layout, readability_layout=readability_layout,
                                        readability_phase=readability_phase, route_tradeoff=route_tradeoff,
                                        attachment_layout=attachment_layout,
                                        **({'branch_layout':branch_layout} if branch_layout=='auto' else {}),
                                        **({'passive_skeleton':passive_skeleton} if passive_skeleton=='auto' else {}),
                                        **({'simplify_policy':simplify_routes,'simplify_seconds':simplify_seconds}
                                           if passive_skeleton=='auto' else {}),
                                        **({'column_layout': column_layout} if column_layout != 'off' else {}))
            except ROUTING_FAILURES as exc:
                if getattr(exc, 'diagnostics', {}).get('reason') == 'power_connections':
                    raise
                _check_source(source, source_hash)
                stages.append(_failed_stage('normal', exc, perf_counter() - started))
                primary_rows = deepcopy(getattr(exc, '_primary_placements', None))
                primary_deadline = getattr(exc, '_primary_repair_deadline', None)
                result = None
                if primary_rows and primary_deadline is not None and perf_counter() < primary_deadline:
                    from netlist2schematic.recovery.primary_recovery import repair
                    repair_started = perf_counter()
                    result, repair_report, primary_rows = repair(primary_rows, deadline=primary_deadline)
                    if result is not None:
                        stages.append({**_valid_stage('primary_repair', result, perf_counter()-repair_started),
                                       'primary_repair': deepcopy(repair_report)})
                    else:
                        stages.append(dict(stage='primary_repair',status='failed',
                            elapsed_seconds=perf_counter()-repair_started,diagnostics=repair_report))
                if result is not None:
                    _check_source(source, source_hash)
                elif policy == 'off' and rescue_policy == 'off':
                    raise
                context = deepcopy(getattr(exc, 'retry_context', None))
                checkpoint = deepcopy(getattr(exc, '_rescue_context', None))
                retry_options = getattr(exc, 'retry_options', None) or options
                recovery_candidates = getattr(exc, '_recovery_candidates', None)
                if primary_rows:
                    from netlist2schematic.recovery.primary_recovery import context_for_recovery
                    chosen = context_for_recovery(primary_rows)
                    if chosen is not None:
                        context = deepcopy(chosen['context'])
                        checkpoint = deepcopy(chosen.get('checkpoint'))
                        retry_options = deepcopy(chosen['options'])
                    recovery_candidates = [row for row in primary_rows if row.get('checkpoint') is not None]
                available_rescue = (budget.allocate('local_rescue', rescue_seconds, reserve=finishing_reserve)
                                    if result is None else 0.)
                if result is not None:
                    pass
                elif recovery_candidates:
                    result = _try_candidate_rescues(recovery_candidates, rescue_policy,
                        available_rescue, stages, postroute_regions=region_layout=='auto')
                else:
                    result = _try_local_rescue(context, checkpoint, retry_options,
                        rescue_policy, available_rescue, stages, allow_module_channels=True,
                        **({'postroute_regions':True} if region_layout=='auto' else {}))
                _check_source(source, source_hash)
                if result is None and policy == 'off':
                    if stages[-1]['status'] == 'failed':
                        raise RoutingFailure('No verified route completed in the recovery stages',
                            {'reason': 'recovery_failed', 'stages': deepcopy(stages)}) from exc
                    raise
                available_spacing = (budget.allocate('spacing_retry', spacing_seconds, reserve=finishing_reserve)
                                     if result is None else 0.)
                if result is None and context is not None and available_spacing > 0:
                    from netlist2schematic.recovery.spacing_retry import retry_spacing
                    print(f'Normal routing failed; spacing retry x{spacing_scale:g}, '
                          f'budget={available_spacing:g}s', flush=True)
                    started = perf_counter()
                    try:
                        result = retry_spacing(deepcopy(context), routing_options=retry_options,
                                               scale=spacing_scale, seconds=available_spacing)
                    except ROUTING_FAILURES as retry_exc:
                        stages.append(_failed_stage('spacing_retry', retry_exc,
                                                    perf_counter() - started))
                    else:
                        stages.append(_valid_stage('spacing_retry', result,
                                                   perf_counter() - started))
                elif result is None:
                    stages.append({'stage': 'spacing_retry', 'status': 'skipped',
                                   'reason': ('disabled' if spacing_seconds == 0 else 'time_budget' if available_spacing <= 0 else 'no_attempted_layout')})
                _check_source(source, source_hash)
                if result is None:
                    available_bus = budget.allocate('bus_fallback', fallback_seconds, reserve=finishing_reserve)
                    if available_bus <= 0:
                        raise _time_budget_failure(budget, stages) from exc
                    result = _bus_result(source, cell, seed, options, available_bus, stages,
                                         trigger='normal_routing_failed')
            else:
                stages.append(_valid_stage('normal', result, perf_counter() - started))
        _check_source(source, source_hash)
    except ROUTING_FAILURES as exc:
        _record_failure(exc, diagnostic_path, source)
        raise
    placement, comps, nets, comp_index, metadata, routed_result = result
    metadata = deepcopy(metadata)
    metadata.setdefault('routing_stage', 'normal')
    metadata.setdefault('passive_layout_policy', 'fixed')
    metadata.setdefault('passive_layout', {
        'version': 'fixed-rows-v1', 'policy': 'fixed',
        'reason': 'deterministic_bus' if metadata['routing_stage'] == 'bus_fallback'
                  else 'saved_candidate'})
    metadata['recovery'] = {'policy': policy, 'local_rescue': rescue_policy,
                            'rescue_seconds': rescue_seconds, 'stages': stages}
    if len(set(placement.cell_of)) != len(comps) or any(p is None for p in placement.cell_of):
        raise ValueError('Placement contains unassigned or duplicate cells')
    data = {
        'format_version': 1, 'source_netlist': str(source), 'source_cell': cell,
        'source_sha256': source_hash,
        'supply_marker_policy': par.CURRENT_POLICY,
        'analog_canvas_root': str(resource_root()), 'mode': mode,
        'seed': seed, 'iterations': iterations, **metadata,
        'time_budget': budget.snapshot(),
        'requested_passive_layout': passive_layout,
        'requested_symmetry_layout': symmetry_layout,
        'requested_structure_layout': structure_layout,
        'requested_structure_phase': structure_phase,
        'requested_candidate_budget': candidate_budget,
        'requested_port_preflight': port_preflight,
        **({'requested_region_layout': region_layout} if region_layout != 'off' else {}),
        **({'requested_readability_layout': readability_layout,
            'requested_readability_phase': readability_phase} if readability_layout != 'off' else {}),
        **({'requested_attachment_layout': attachment_layout} if attachment_layout != 'off' else {}),
        **({'requested_column_layout': column_layout} if column_layout != 'off' else {}),
        **({'requested_branch_layout':branch_layout} if branch_layout=='auto' else {}),
        **({'requested_passive_embedding': passive_embedding} if passive_embedding != 'off' else {}),
        **({'requested_passive_skeleton':passive_skeleton} if passive_skeleton=='auto' else {}),
        **({'presentation':{'style':'clean'}} if presentation=='clean' else {}),
        'placement': _saved_positions(placement, comps),
    }
    return _finish(data, par, placement, comps, nets, comp_index, base, destination,
                   protected_paths={source}, options=options, routed_result=routed_result,
                   simplify_routes=simplify_routes, simplify_seconds=simplify_seconds,
                   diagram_budget=budget,
                   net_labels=net_labels, route_tradeoff=route_tradeoff,
                   **({'power_rails':power_rails} if power_rails != 'off' else {}),
                   formal_output=formal_output, formal_power_rails=formal_power_rails,
                   **({'embed_passives':True} if passive_embedding=='auto' else {}))


def _time_budget_failure(budget, stages):
    return RoutingFailure('The diagram time budget is exhausted; no complete verified result',
        {'reason':'diagram_time_budget', 'time_budget':budget.snapshot(), 'stages':deepcopy(stages)})


def _resolve_branch_policy(policy, mode='layered', style='structured', columns='auto',
                           *others, saved=False):
    """Organize new compatible layouts by default without moving saved layouts."""
    if policy is None:
        compatible = (not saved and mode == 'layered' and style == 'structured'
                      and columns == 'auto' and all(value == 'off' for value in others))
        policy = DEFAULT_BRANCH_LAYOUT if compatible else 'off'
    if saved and policy != 'off':
        raise ValueError('saved-layout operations preserve coordinates; they cannot request branch layout')
    _validate_branch_policy(policy, mode, style, columns, *others)
    return policy


def _validate_branch_policy(policy,mode='layered',style='structured',columns='auto',*others):
    if policy not in ('off','auto'):
        raise ValueError('branch_layout must be off or auto')
    if policy=='auto' and (mode!='layered' or style!='structured' or columns!='auto'
                           or any(v!='off' for v in others)):
        raise ValueError('branch_layout auto requires structured columns and no competing layout experiment')


def _validate_region_policy(region_layout, structure_layout='off', symmetry_layout='off'):
    if region_layout not in ('auto', 'off'):
        raise ValueError('region_layout must be auto or off')
    if region_layout == 'auto' and (structure_layout == 'auto' or symmetry_layout == 'auto'):
        raise ValueError('region_layout auto cannot be combined with structure_layout auto or symmetry_layout auto')


def _validate_route_tradeoff(value):
    if value not in ('strict', 'balanced'):
        raise ValueError('route_tradeoff must be strict or balanced')


def _validate_readability_policy(policy, phase=5, region='off', structure='off', symmetry='off'):
    if policy not in ('off', 'auto'):
        raise ValueError('readability_layout must be off or auto')
    if type(phase) is not int or phase not in (2, 3, 4, 5):
        raise ValueError('readability_phase must be 2, 3, 4 or 5')
    if policy == 'auto' and 'auto' in (region, structure, symmetry):
        raise ValueError('readability layout cannot be combined with region, structure or symmetry auto')


def _validate_attachment_policy(policy, *, mode='layered', layout_style='structured',
                                passive_layout='flexible', readability='off', region='off',
                                structure='off', symmetry='off'):
    if policy not in ('off', 'passive', 'all'):
        raise ValueError('attachment_layout must be off, passive or all')
    if policy == 'off':
        return
    if 'auto' in (readability, region, structure, symmetry):
        raise ValueError('attachment layout cannot be combined with readability, region, structure or symmetry auto')
    if mode != 'layered' or layout_style != 'structured' or passive_layout != 'flexible':
        raise ValueError('attachment layout requires structured layered layouts with flexible passives')


def _validate_passive_embedding(policy, mode='layered', style='structured', mobility='flexible', *others):
    if policy not in ('off', 'auto'):
        raise ValueError('passive_embedding must be off or auto')
    if policy == 'auto' and (mode != 'layered' or style != 'structured' or mobility != 'flexible' or any(p != 'off' for p in others)):
        raise ValueError('passive embedding requires structured flexible layouts with other layout experiments off')


def _resolve_skeleton_policy(policy, mode='layered', style='structured', mobility='flexible',
                             *others, saved=False):
    if policy is not None:
        return policy
    return ('auto' if not saved and mode == 'layered' and style == 'structured'
            and mobility == 'flexible' and all(p == 'off' for p in others) else 'off')


def _validate_passive_skeleton(policy,mode='layered',style='structured',mobility='flexible',*others):
    if policy not in ('off','auto'):
        raise ValueError('passive_skeleton must be off or auto')
    if policy=='auto' and (mode!='layered' or style!='structured' or mobility!='flexible' or any(p!='off' for p in others)):
        raise ValueError('passive skeleton requires structured flexible layouts with other layout experiments off')


def _resolve_column_policy(policy, mode='layered', style='structured', *others, saved=False):
    """Default new structured layouts to columns; saved and other modes stay put."""
    if policy is None:
        compatible = mode == 'layered' and style == 'structured' and all(p == 'off' for p in others)
        policy = DEFAULT_COLUMN_LAYOUT if compatible and not saved else 'off'
    _validate_column_policy(policy, mode, style, *others)
    return policy


def _validate_column_policy(policy, mode='layered', style='structured', *others):
    if policy not in ('off', 'auto'):
        raise ValueError('column_layout must be off or auto')
    if policy == 'auto' and (mode != 'layered' or style != 'structured'):
        raise ValueError('column_layout auto requires structured layered layouts')
    if policy == 'auto' and any(p != 'off' for p in others):
        raise ValueError('column_layout auto cannot be combined with other experimental layouts')


def _normal_result(source, par, mode, layout_style, cell, iterations, seed,
                   quality_seconds, candidate_id, options, *, passive_layout='flexible',
                   symmetry_layout='off', structure_layout='off', structure_phase=3,
                   candidate_budget='sequential',port_preflight='off', region_layout='off',
                   readability_layout='off', readability_phase=5, route_tradeoff='strict',
                   attachment_layout='off', column_layout='off', passive_skeleton='off',
                    simplify_policy='safe', simplify_seconds=5, branch_layout='off',
                    capture_failed_candidate=False, layout_budget=None):
    if mode == 'layered' and layout_style == 'structured':
        from netlist2schematic.flow.aesthetic_flow import select_layout
        return select_layout(source, cell=cell, iterations=iterations, seed=seed,
                             quality_seconds=quality_seconds, routing_options=options,
                             candidate_id=candidate_id, passive_layout=passive_layout,
                             symmetry_layout=symmetry_layout, structure_layout=structure_layout,
                             structure_phase=structure_phase,candidate_budget=candidate_budget,
                             port_preflight=port_preflight, region_layout=region_layout,
                             readability_layout=readability_layout, readability_phase=readability_phase,
                             route_tradeoff=route_tradeoff,
                             **({'layout_budget':layout_budget} if layout_budget is not None else {}),
                              **({'branch_layout':branch_layout} if branch_layout=='auto' else {}),
                             **({'attachment_layout': attachment_layout} if attachment_layout != 'off' else {}),
                             **({'passive_skeleton':passive_skeleton} if passive_skeleton=='auto' else {}),
                             **({'simplify_policy':simplify_policy,'simplify_seconds':simplify_seconds}
                                if passive_skeleton=='auto' else {}),
                             **({'capture_failed_candidate':True} if capture_failed_candidate else {}),
                             **({'column_layout': column_layout} if column_layout != 'off' else {}))
    elif mode == 'layered':
        layered = load_local('place_layered', 'place-layered.py')
        placement, comps, nets, comp_index, metadata = layered.create_placement(
            source, cell=cell, iterations=iterations, seed=seed)
    else:
        pn = load_local('parse_netlist', 'parse-netlist.py')
        doc = pn.parse(source, cell=cell)
        comps, nets = doc['components'], doc['nets']
        if not comps:
            raise ValueError('No supported devices in the selected circuit')
        comp_index = {comp['id']: i for i, comp in enumerate(comps)}
        placement = par.Placement(comps, random.Random(seed))
        energy, signal_nets, _ = par.sa(placement, nets, comp_index, iterations=iterations)
        _, optimization_metrics = par.route(signal_nets, placement, comp_index)
        metadata = dict(source_note='baseline', levels={}, attach={}, structs=[],
                        sym_pairs=[], energy=energy, optimization_metrics=optimization_metrics)
    metadata['layout_style'] = 'legacy'
    metadata['passive_layout_policy'] = 'fixed'
    metadata['passive_layout'] = {'version': 'fixed-rows-v1', 'policy': 'fixed',
                                  'reason': 'legacy_layout'}
    try:
        routed_result = final_route(par, nets, placement, comp_index, options=options)
    except ROUTING_FAILURES as exc:
        exc.retry_context = deepcopy((placement, comps, nets, comp_index, metadata))
        exc.retry_options = options
        raise
    return placement, comps, nets, comp_index, metadata, routed_result


def _check_source(source, expected_hash):
    if hashlib.sha256(Path(source).read_bytes()).hexdigest() != expected_hash:
        raise ValueError('Source netlist changed while the flow was running; rerun with the current input')


def _saved_positions(placement, comps):
    rows={comp['id']:{'row':placement.cell_of[i][0],'col':placement.cell_of[i][1],
                      'orient':placement.orient[i]} for i,comp in enumerate(comps)}
    for comp in comps:
        if 'hidden_nodes' in comp:
            rows[comp['id']]['hidden_nodes'] = deepcopy(comp['hidden_nodes'])
    if hasattr(placement,'offset_x'):
        if len(placement.offset_x)!=len(comps) or any(type(x) not in (int,float) or not isfinite(x)
                for x in placement.offset_x):
            raise ValueError('Invalid placement horizontal offsets')
        for i,comp in enumerate(comps):rows[comp['id']]['dx']=placement.offset_x[i]
    if hasattr(placement,'passive_local_offsets'):
        from netlist2schematic.common.passive_coordinates import validate_passive_offsets
        validate_passive_offsets(placement, comps)
        for i,comp in enumerate(comps):
            if any(placement.passive_local_offsets[i]):
                rows[comp['id']]['local_offset']=list(placement.passive_local_offsets[i])
    return rows


def _rescue_policy(value, automatic):
    if value not in (None, 'auto', 'off'):
        raise ValueError('local_rescue must be auto or off')
    return value if value is not None else ('auto' if automatic else 'off')


def _validate_rescue_seconds(seconds):
    if type(seconds) not in (int, float) or not isfinite(seconds) or seconds < 0:
        raise ValueError('rescue_seconds must be finite and >= 0')


def _validate_simplification(policy, seconds):
    if policy not in ('safe', 'off'):
        raise ValueError('simplify_routes must be safe or off')
    from netlist2schematic.postprocess.simplify_budget import validate_simplify_seconds
    validate_simplify_seconds(seconds)


def _validate_formal_options(policy, supplies):
    if policy not in ('auto', 'off'):
        raise ValueError('formal_output must be auto or off')
    if supplies not in ('auto', 'off'):
        raise ValueError('formal_power_rails must be auto or off')


def _routes_sha256(routed):
    """Fingerprint drawn geometry independently of segment cuts and ordering."""
    from netlist2schematic.routing.routing_rules import merge_runs
    canonical = [(net, [[[float(value) for value in point] for point in segment]
                        for segment in merge_runs(segments)])
                 for net, segments in sorted(routed)]
    return hashlib.sha256(json.dumps(canonical, separators=(',', ':'),
                                    ensure_ascii=True).encode('utf-8')).hexdigest()


def _simplification_context_sha256(data, par):
    geometry = hashlib.sha256(json.dumps(par.GEO_DOC, sort_keys=True,
        separators=(',', ':'), ensure_ascii=True).encode('utf-8')).hexdigest()
    context = {key: data.get(key) for key in
               ('source_sha256', 'source_cell', 'placement', 'layout_grid', 'power_connections')}
    context['symbol_geometry_sha256'] = geometry
    return hashlib.sha256(json.dumps(context, sort_keys=True, separators=(',', ':'),
                                    ensure_ascii=True).encode('utf-8')).hexdigest()


def _postprocess_routes(data, par, placement, comps, nets, comp_index, routed_result,
                        options, policy, seconds, *, allow_verified_replay=False,
                        route_tradeoff='strict', candidate_limit=None):
    """Safely finish one validated route for comparison or publication."""
    routed, metrics, validation = routed_result
    _validate_route_tradeoff(route_tradeoff)
    data = deepcopy(data)
    automatic = seconds == 'auto'
    reason = ('bus_fallback' if is_bus_layout({**data, 'validation': validation}) else
              'disabled' if policy == 'off' else 'zero_budget' if seconds == 0 else None)
    if reason is not None:
        data['route_simplification'] = {
            'mode': policy, 'status': 'skipped', 'budget_seconds': 0 if automatic else seconds,
            'budget_selection': {'mode': 'auto' if automatic else 'fixed',
                                 'requested_seconds': seconds, 'status': 'skipped',
                                 'selected_seconds': 0 if automatic else seconds},
            'before_metrics': deepcopy(metrics), 'after_metrics': deepcopy(metrics),
            'changed_nets': [], 'changed_net_count': 0, 'candidate_counts': {},
            'elapsed_seconds': 0.0, 'stop_reason': reason}
        return data, routed_result
    from netlist2schematic.postprocess.simplify_routes import simplify_routes as simplify, VERSION
    effective_options = options or saved_routing_options({'validation': validation})
    routing_parameters = json.loads(json.dumps(asdict(effective_options)))
    # A saved result can have stopped at its finite budget. Reprocessing that
    # exact verified geometry with unchanged inputs must not keep optimizing it
    # indefinitely. A changed route, layout, resource, rule or budget invalidates
    # this replay shortcut; the caller has already revalidated saved geometry.
    previous = data.get('route_simplification')
    context_sha = _simplification_context_sha256(data, par)
    from netlist2schematic.postprocess.simplify_budget import AUTO_CONFIG, ESTIMATOR_VERSION, estimate_simplify_budget
    previous_selection = previous.get('budget_selection', {}) if isinstance(previous, dict) else {}
    if not isinstance(previous_selection, dict):
        previous_selection = {}
    if automatic:
        selection_matches = (previous_selection.get('mode') == 'auto'
            and previous_selection.get('estimator_version') == ESTIMATOR_VERSION
            and previous_selection.get('config') == AUTO_CONFIG
            and previous_selection.get('selected_seconds') in AUTO_CONFIG['levels']
            and previous.get('budget_seconds') == previous_selection.get('selected_seconds'))
    else:
        selection_matches = (previous_selection.get('mode', 'fixed') == 'fixed'
            and isinstance(previous, dict) and previous.get('budget_seconds') == seconds)
    if (allow_verified_replay and isinstance(previous, dict)
            and previous.get('version') == VERSION
            and previous.get('tradeoff', {}).get('policy', 'strict') == route_tradeoff
            and previous.get('parameters',{}).get('max_candidates') == (512 if candidate_limit is None else candidate_limit)
            and selection_matches
            and previous.get('routing_parameters') == routing_parameters
            and previous.get('context_sha256') == context_sha
            and previous.get('output_routes_sha256') == _routes_sha256(routed)):
        data['route_simplification'] = deepcopy(previous)
        data['route_simplification']['verified_saved_replay'] = True
        return data, routed_result
    selection = (estimate_simplify_budget(placement, comps, nets, comp_index, routed)
                 if automatic else {'mode': 'fixed', 'selected_seconds': seconds})
    selection = deepcopy(selection)
    selection.update(requested_seconds=seconds, input_routes_sha256=_routes_sha256(routed))
    allocated_seconds = selection['selected_seconds']
    simplified, final_metrics, checked, report = simplify(
        par, nets, placement, comp_index, routed_result,
        options=effective_options, seconds=allocated_seconds,
        **({'max_candidates':candidate_limit} if candidate_limit is not None else {}),
        **({'tradeoff': route_tradeoff} if route_tradeoff != 'strict' else {}))
    final_validation = deepcopy(validation)
    final_validation.update(checked)
    # Search diagnostics describe the original selected router invocation, not
    # shortcut enumeration. Keep that provenance even when validation replaces
    # some fields with freshly checked geometry.
    if 'search' in validation:
        final_validation['search'] = deepcopy(validation['search'])
    if 'router' in validation:
        final_validation['router'] = validation['router']
    from netlist2schematic.layout.layout_quality import evaluate_quality
    final_quality = evaluate_quality(par, placement, comps, nets, comp_index,
                                     simplified, final_metrics, data.get('structs', []))
    report = deepcopy(report)
    report.update(mode=policy, routing_parameters=routing_parameters,
                  budget_selection=selection,
                  context_sha256=context_sha, output_routes_sha256=_routes_sha256(simplified),
                  quality_before=deepcopy(data.get('quality')), quality_after=deepcopy(final_quality))
    quality = deepcopy(data.get('quality')) if isinstance(data.get('quality'), dict) else {}
    quality.update(score=final_quality['score'], details=final_quality,
                   candidate_metrics_stage='before_route_simplification')
    data['quality'] = quality
    data['route_simplification'] = report
    return data, (simplified, final_metrics, final_validation)


def _try_candidate_rescues(candidates, policy, seconds, stages, *, postroute_regions=False):
    """Try independent normal failures within one cumulative rescue budget."""
    if policy == 'off' or seconds == 0:
        return _try_local_rescue(None, None, None, policy, seconds, stages)
    from netlist2schematic.recovery.candidate_rescue import VERSION, rank_candidates
    started = perf_counter()
    deadline = started + seconds
    ranked = rank_candidates(candidates)
    report = dict(version=VERSION, budget_seconds=seconds,
                  policy='primary_then_completed_terminals_shared_budget',
                  candidates=[summary for _, summary in ranked], attempts=[])
    for position, (candidate, summary) in enumerate(ranked):
        remaining = deadline - perf_counter()
        if remaining <= 0:
            break
        # Reserve a fair opportunity for each remaining scene. Unused time
        # carries forward; no attempt receives a fresh full-stage budget.
        allowance = remaining / (len(ranked) - position)
        attempt_deadline = min(deadline, perf_counter() + allowance)
        attempt_stages = []
        print(f"Local rescue candidate {summary['candidate_id']}: "
              f"{summary['completed_nets']}/{summary['total_nets']} nets complete, "
              f"budget={allowance:.2f}s", flush=True)
        result = _try_local_rescue(candidate['context'], candidate['checkpoint'],
            candidate['options'], policy, allowance, attempt_stages,
            postroute_regions=postroute_regions, deadline=attempt_deadline,
            allow_module_channels=True)
        attempt = attempt_stages[-1]
        attempt.update(candidate_id=summary['candidate_id'], allocated_seconds=allowance,
                       progress=deepcopy(summary))
        report['attempts'].append(attempt)
        if result is not None:
            report.update(status='valid', selected_candidate=summary['candidate_id'],
                          elapsed_seconds=round(perf_counter()-started, 6),
                          stop_reason='first_verified_result')
            stages.append({**_valid_stage('local_rescue', result, perf_counter()-started),
                           'candidate_recovery': deepcopy(report)})
            result[4]['local_rescue'].update(candidate_recovery=deepcopy(report),
                                             prior_stages=deepcopy(stages[:-1]))
            return result
    report.update(status='failed', elapsed_seconds=round(perf_counter()-started, 6),
                  stop_reason='time_budget' if perf_counter() >= deadline else 'scenes_exhausted')
    failure = RoutingFailure('No saved candidate completed within the local rescue budget',
        {'reason': 'candidate_rescue_exhausted', 'candidate_recovery': report})
    stages.append(_failed_stage('local_rescue', failure, perf_counter()-started))
    return None


def _try_local_rescue(context, checkpoint, options, policy, seconds, stages,*,postroute_regions=False,
                      deadline=None, allow_module_channels=False):
    """Only the top-level failed-normal path may invoke this recovery stage."""
    reason = ('disabled' if policy == 'off' or seconds == 0 else
              'no_attempted_layout' if context is None else
              'no_failure_checkpoint' if checkpoint is None else None)
    if reason is not None:
        stages.append({'stage': 'local_rescue', 'status': 'skipped', 'reason': reason})
        return None
    from netlist2schematic.recovery.local_rescue import rescue_routing
    print(f'Normal routing failed; local rescue, budget={seconds:g}s', flush=True)
    started = perf_counter()
    end = min(started + seconds, deadline) if deadline is not None else started + seconds
    channel_report = None
    try:
        frozen_context, frozen_checkpoint, frozen_options = deepcopy((context, checkpoint, options))
        result = None
        if allow_module_channels:
            from netlist2schematic.recovery.module_channels import eligible, rescue as change_channels
            if eligible(frozen_context, frozen_checkpoint):
                channel_deadline = min(end, perf_counter()+min(12., max(0., end-perf_counter())*.5))
                result, channel_report = change_channels(frozen_context, frozen_checkpoint,
                    frozen_options, deadline=channel_deadline)
        available = ((seconds if deadline is None else end-perf_counter())
                     if channel_report is None else end-perf_counter())
        if result is None:
            if available <= 0:
                raise RoutingFailure('Local rescue preparation exhausted its allocated time',
                                     {'reason': 'quality_time_budget', 'stage': 'rescue_preparation'})
            result = rescue_routing(frozen_context, frozen_checkpoint,
                                    routing_options=frozen_options, seconds=available)
            if channel_report is not None:
                result[4]['local_rescue']['module_channels'] = deepcopy(channel_report)
        if not result[5][2].get('valid', False):
            raise RoutingFailure('Local rescue did not pass final validation',
                                 {'reason': 'local_rescue_validation'})
        if postroute_regions and perf_counter()<end:
            from netlist2schematic.flow.aesthetic_flow import _postroute_regions
            placement,comps,nets,index,metadata,routed=result
            par=load_local('place_and_route','place-and-route.py')
            placement,metadata,routed=_postroute_regions(
                par,placement,comps,nets,index,metadata,routed,options=options,
                deadline=end,stage='local_rescue')
            # The source route/score remains history; exported quality describes
            # the current verified geometry before the existing simplifier.
            if metadata.get('layout_regions',{}).get('postroute_budget'):
                from netlist2schematic.layout.layout_quality import evaluate_quality
                quality=evaluate_quality(par,placement,comps,nets,index,routed[0],routed[1],
                                         metadata.get('structs',()))
                old_quality=deepcopy(metadata.get('quality'))
                metadata['quality']={**deepcopy(old_quality or {}),'score':quality['score'],'details':quality,
                    'candidate_metrics_stage':'after_region_postroute_before_route_simplification',
                    'current_metrics_stage':'after_region_postroute'}
                for candidate in metadata['quality'].get('candidates',()):
                    if str(candidate.get('candidate_id'))==str(metadata.get('candidate_id')):
                        candidate.update(metrics=deepcopy(routed[1]),score=quality['score'])
                metadata['layout_regions']['postroute_quality']=dict(before=old_quality,after=quality)
                metadata.setdefault('local_rescue',{})['geometry_stage']='before_region_postroute'
                metadata['local_rescue']['postroute_layout_changed']=(
                    list(placement.column_x)!=list(context[0].column_x)
                    or list(placement.cell_of)!=list(context[0].cell_of)
                    or list(placement.orient)!=list(context[0].orient)
                    or list(getattr(placement,'offset_x',()))!=list(getattr(context[0],'offset_x',()))
                    or list(getattr(placement,'passive_local_offsets',()))!=list(getattr(context[0],'passive_local_offsets',())))
            result=placement,comps,nets,index,metadata,routed
    except ROUTING_FAILURES as exc:
        if getattr(exc, 'diagnostics', {}).get('reason') == 'power_connections':
            raise
        if channel_report is not None:
            exc.diagnostics['module_channels'] = deepcopy(channel_report)
        stages.append(_failed_stage('local_rescue', exc, perf_counter() - started))
        return None
    stages.append(_valid_stage('local_rescue', result, perf_counter() - started))
    result[4]['routing_stage'] = 'local_rescue'
    result[4].setdefault('local_rescue', {})['prior_stages'] = deepcopy(stages[:-1])
    return result


def _failed_stage(stage, exc, seconds):
    return {'stage': stage, 'status': 'failed', 'message': str(exc),
            'elapsed_seconds': round(seconds, 6),
            'diagnostics': deepcopy(getattr(exc, 'diagnostics', {}))}


def _valid_stage(stage, result, seconds):
    return {'stage': stage, 'status': 'valid', 'elapsed_seconds': round(seconds, 6),
            'metrics': deepcopy(result[5][1])}


def _bus_result(source, cell, seed, options, seconds, stages, *, trigger):
    from netlist2schematic.recovery.fallback_bus import create_fallback
    print(f'Constructive bus fallback: budget={seconds:g}s; no SA or A*', flush=True)
    started = perf_counter()
    try:
        result = create_fallback(source, cell=cell, seed=seed, routing_options=options,
                                 deadline=started + seconds)
    except ROUTING_FAILURES as exc:
        stages.append(_failed_stage('bus_fallback', exc, perf_counter() - started))
        raise RoutingFailure('No verified route completed in the recovery stages',
                             {'reason': 'recovery_failed', 'stages': deepcopy(stages)}) from exc
    stages.append(_valid_stage('bus_fallback', result, perf_counter() - started))
    result[4].setdefault('fallback', {}).update(trigger=trigger, budget_seconds=seconds,
        elapsed_seconds=round(perf_counter() - started, 6),
        prior_stages=deepcopy(stages[:-1]))
    return result


def _output_targets(base, mode, destination, protected_paths=()):
    """Check every artifact path before routing or recording a failure."""
    destination = Path(destination).resolve()
    if mode not in ('baseline', 'layered'):
        raise ValueError(f'Invalid saved layout mode: {mode!r}')
    if not base or base in ('.', '..') or any(character in base for character in '/\\:\0'):
        raise ValueError('Output base must be a single filename component')
    names = (f'{base}-{mode}.svg', f'{base}-clean.svg', f'{base}-placement.json')
    protected = {Path(path).resolve() for path in protected_paths}
    diagnostic_path = destination / 'routing-diagnostics.json'
    if any((destination / name).resolve() in protected for name in (*names, diagnostic_path.name)):
        raise ValueError('Output artifacts must differ from source netlist and placement JSON')
    if diagnostic_path.exists():
        try:
            previous_diagnostic = read_json(diagnostic_path)
        except (ValueError, OSError):
            previous_diagnostic = None
        if not isinstance(previous_diagnostic, dict) or previous_diagnostic.get('diagnostic_format') != 'sa-routing-v1':
            raise ValueError(f'Refusing to overwrite an unrelated diagnostics file: {diagnostic_path}')
    return names, diagnostic_path


def _record_failure(exc, diagnostic_path, source):
    diagnostics = getattr(exc, 'diagnostics', None)
    if diagnostics is not None:
        write_json(diagnostic_path, {
            'diagnostic_format': 'sa-routing-v1',
            'valid': False, 'message': str(exc),
            'source_netlist': str(source), 'diagnostics': diagnostics})


def _finish(data, par, placement, comps, nets, comp_index, base, destination,
            *, protected_paths=(), options=None, routed_result=None,
            simplify_routes='safe', simplify_seconds=5, allow_verified_replay=False,
            input_hashes=None, net_labels='off', route_tradeoff='strict',embed_passives=False,
            power_rails='off', formal_output='off', formal_power_rails='auto', diagram_budget=None):
    """Route and validate before staging any success artifacts."""
    destination = Path(destination).resolve()
    _validate_formal_options(formal_output, formal_power_rails)
    _validate_simplification(simplify_routes, simplify_seconds)
    _validate_route_tradeoff(route_tradeoff)
    if net_labels not in ('off', 'auto'):
        raise ValueError('net_labels must be off or auto')
    if power_rails not in ('off', 'auto'):
        raise ValueError('power_rails must be off or auto')
    names, diagnostic_path = _output_targets(base, data.get('mode', 'layered'), destination, protected_paths)
    try:
        routed, metrics, validation = (routed_result if routed_result is not None else
            final_route(par, nets, placement, comp_index, options=options))
    except ValueError as exc:
        _record_failure(exc, diagnostic_path, data['source_netlist'])
        raise
    source = Path(data['source_netlist'])
    expected_hash = data.get('source_sha256') or hashlib.sha256(source.read_bytes()).hexdigest()
    _check_source(source, expected_hash)
    data = deepcopy(data)
    data['source_sha256'] = expected_hash
    candidate_cleanup = data.pop('_candidate_cleanup', None)
    cleanup_seconds = simplify_seconds
    cleanup_candidate_limit = None
    if candidate_cleanup is not None:
        # Selection already spent this run's shared cleanup budget. Revalidate
        # its fingerprint through the ordinary replay guard instead of charging
        # another full budget to the winner. The private marker is never saved.
        if (candidate_cleanup['policy'] != simplify_routes
                or candidate_cleanup['requested_seconds'] != simplify_seconds):
            raise ValueError('Candidate cleanup policy changed before output')
        cleanup_seconds = candidate_cleanup['allocated_seconds']
        cleanup_candidate_limit = candidate_cleanup['allocated_candidates']
        allow_verified_replay = True
    data, (routed, metrics, validation) = _postprocess_routes(
        data, par, placement, comps, nets, comp_index, (routed, metrics, validation), options,
        simplify_routes, cleanup_seconds, allow_verified_replay=allow_verified_replay,
        **({'candidate_limit':cleanup_candidate_limit} if cleanup_candidate_limit is not None else {}),
        route_tradeoff=route_tradeoff)
    if embed_passives and not is_bus_layout(data):
        from netlist2schematic.plugins.passive_embedding.safe_postroute import optimize
        def clean_proposal(proposal, trial, candidate, remaining):
            proposal=deepcopy(proposal)
            proposal['route_simplification_before_passive_embedding']=proposal.pop('route_simplification',None)
            proposal['placement']=_saved_positions(trial,comps)
            return _postprocess_routes(proposal,par,trial,comps,nets,comp_index,candidate,options,
                simplify_routes,min(2.,remaining) if simplify_seconds!=0 else 0.,route_tradeoff=route_tradeoff)
        placement,data,(routed,metrics,validation)=optimize(par,placement,comps,nets,comp_index,data,
            (routed,metrics,validation),options,seconds=5.,postprocess=clean_proposal)
        data['placement']=_saved_positions(placement,comps)
        if data.get('passive_embedding',{}).get('applied'):
            # Recompute even with wire simplification disabled: these routes
            # belong to new passive coordinates, not the original SA winner.
            from netlist2schematic.layout.layout_quality import evaluate_quality
            final_quality=evaluate_quality(par,placement,comps,nets,comp_index,
                routed,metrics,data.get('structs',[]))
            quality=deepcopy(data.get('quality',{}))
            quality.update(score=final_quality['score'],details=final_quality,
                candidate_metrics_stage='before_passive_embedding')
            data['quality']=quality
        _check_source(source,expected_hash)
    if isinstance(data.get('layout_hierarchy'), dict):
        from netlist2schematic.layout.structure_hierarchy import hierarchy_report
        data['layout_hierarchy'] = hierarchy_report(placement, data['layout_hierarchy'])
        data['layout_hierarchy']['measurement_stage'] = 'final_output'
    if isinstance(data.get('layout_columns'), dict) and data['layout_columns'].get('plan'):
        from netlist2schematic.plugins.columns.column_layout import measure_columns
        data['layout_columns']['current'] = measure_columns(placement, comp_index, data['layout_columns']['plan'])
        data['layout_columns']['measurement_stage'] = 'final_output'
        data['layout_columns']['routing_stage'] = data.get('routing_stage', 'normal')
    if isinstance(data.get('layout_branches'),dict):
        from netlist2schematic.plugins.organization.branch_layout import refresh
        data=refresh(placement,comps,comp_index,data,stage='final_output')
    if isinstance(data.get('passive_embedding'), dict) and data['passive_embedding'].get('plan'):
        from netlist2schematic.plugins.passive_embedding.passive_embedding import measure
        data['passive_embedding']['current'] = measure(placement, comps, comp_index, data['passive_embedding']['plan'])
        data['passive_embedding']['measurement_stage'] = 'final_output'
    if isinstance(data.get('passive_skeleton'),dict) and data['passive_skeleton'].get('plan'):
        from netlist2schematic.plugins.passive_skeleton.plan import measure
        data['passive_skeleton']['current']=measure(placement,comps,comp_index,data['passive_skeleton']['plan'])
        data['passive_skeleton']['measurement_stage']='final_output'
    if isinstance(data.get('series_alignment'), dict) and 'relations' in data['series_alignment']:
        from netlist2schematic.layout.series_alignment import measure_series
        data['series_alignment']['current'] = measure_series(
            placement, comp_index, data['series_alignment']['relations'])
        data['series_alignment']['measurement_stage'] = 'final_output'
    if isinstance(data.get('layout_pin_alignment'), dict) and 'relations' in data['layout_pin_alignment']:
        from netlist2schematic.layout.column_pin_alignment import measure as measure_column_pins
        data['layout_pin_alignment']['current'] = measure_column_pins(
            placement, comp_index, data['layout_pin_alignment']['relations'])
        data['layout_pin_alignment']['measurement_stage'] = 'final_output'
    if isinstance(data.get('layout_symmetry'), dict):
        # Recovery may enlarge physical axes. Saved rerouting/redraw never
        # regularizes devices; this only measures the positions being exported.
        from netlist2schematic.plugins.symmetry.symmetry_layout import report_symmetry
        data['layout_symmetry'] = report_symmetry(
            placement, comps, comp_index, data,
            policy=data['layout_symmetry'].get('policy', 'auto'),
            grid_step=validation.get('parameters', {}).get('grid_step', 2.0))
        data['layout_symmetry']['measurement_stage'] = 'final_output'
    if data.get('requested_region_layout') == 'auto' or isinstance(data.get('layout_regions'), dict):
        # Read saved evidence against actual recovery/replay coordinates.  This
        # never seeds, moves or reorients devices (including the bus fallback).
        report = data.setdefault('layout_regions', {
            'policy': 'auto', 'applied': False, 'reason': 'no_region_candidate_evaluated'})
        plan = report.get('plan')
        if plan is not None:
            from netlist2schematic.plugins.region.region_layout import measure_regions
            from netlist2schematic.plugins.region.region_controls import measure_saved_controls
            from netlist2schematic.plugins.region.region_route_ports import measure_saved_paired_controls
            report['metrics'] = measure_regions(placement, comps, comp_index, plan)
            report['control_networks'] = measure_saved_controls(placement, comps, comp_index, plan)
            report['paired_controls'] = measure_saved_paired_controls(placement, comps, comp_index, plan)
        else:
            report['metrics'] = {'measurable': False, 'reason': 'no_saved_region_plan'}
        report['measurement_stage'] = 'final_output'
        report['routing_stage'] = data.get('routing_stage', 'normal')
    if data.get('requested_readability_layout') == 'auto' or isinstance(data.get('layout_readability'), dict):
        from netlist2schematic.plugins.readability.readability_selection import measure_candidate
        data = measure_candidate(par, placement, comps, nets, comp_index, data,
            data.get('layout_readability', {}).get('plan'),
            phase=data.get('requested_readability_phase', data.get('layout_readability', {}).get('phase', 5)),
            stage='final_output')
    if data.get('requested_attachment_layout', 'off') != 'off' or isinstance(data.get('layout_attachments'), dict):
        from netlist2schematic.plugins.attachment.attachment_selection import measure_candidate
        data = measure_candidate(placement, comps, comp_index, data,
            data.get('layout_attachments', {}).get('plan'), stage='final_output',
            policy=data.get('requested_attachment_layout', data.get('layout_attachments', {}).get('policy', 'passive')))
    if data.get('requested_structure_layout') == 'auto' or isinstance(data.get('structure_layout'), dict):
        from netlist2schematic.plugins.layout_shared.layout_relations import build_layout_relations, measure_layout_relations
        from netlist2schematic.netlist.netlist_core import parse_netlist
        relations = data.get('layout_relations')
        if relations is None:
            devices = parse_netlist(source, cell=data.get('source_cell'))
            evidence = data.get('layout_evidence')
            if evidence is None:
                from netlist2schematic.plugins.layout_shared.layout_intent import build_intent
                evidence, relations = build_intent(source, data.get('source_cell'), devices,
                    data.get('structs', ()), comps, nets, comp_index,
                    data.get('requested_structure_phase', 3))
                evidence['consumption'] = {'policy': 'report_only',
                    'reason': 'saved_or_recovery_coordinates', 'stages': []}
                data['layout_evidence'] = evidence
            else:
                relations = build_layout_relations(devices, validated_evidence=evidence)
        data['layout_relations'] = relations
        report = data.setdefault('structure_layout', {
            'policy': 'auto', 'version': 'structure-layout-v1',
            'phase': data.get('requested_structure_phase',1), 'applied': False})
        phase=data.get('requested_structure_phase',report.get('phase',1))
        from netlist2schematic.plugins.structure.structure_selection import prepare_branch_context, measure_structure
        if phase>=3:
            data=prepare_branch_context(source,data.get('source_cell'),placement,comps,nets,comp_index,data)
            report=data['structure_layout']
        report['metrics'] = measure_structure(par,placement,comps,nets,comp_index,data,phase)
        report['measurement_stage'] = 'final_output'
        if isinstance(data.get('branch_alignment'),dict) and phase>=3:
            data['branch_alignment']['current']=report['metrics']['branch_geometry']
            data['branch_alignment']['measurement_stage']='final_output'
        if isinstance(data.get('parallel_attachment_refinement'),dict) and phase>=3:
            data['parallel_attachment_refinement']['current']=report['metrics']['parallel_groups']
            data['parallel_attachment_refinement']['measurement_stage']='final_output'
    if isinstance(data.get('attachment_placement'),dict):
        from netlist2schematic.plugins.layout_shared.attachment_placement import score_attachments
        measured=copy(placement)
        measured.attachment_model={key:deepcopy(data['attachment_placement'].get(key,[]))
                                   for key in ('groups','links')}
        measured.attachment_index=dict(comp_index)
        data['attachment_placement']['current']=score_attachments(measured)
        data['attachment_placement']['measurement_stage']='final_output'
    if 'presentation' in data:
        from netlist2schematic.rendering.presentation import configure_presentation
        data['presentation']=configure_presentation(placement,source,data.get('source_cell'),comps,nets,
                                                     data['presentation'].get('style','legacy'))
    _check_source(source, expected_hash)
    for path, expected in (input_hashes or {}).items():
        if hashlib.sha256(Path(path).read_bytes()).hexdigest() != expected:
            raise ValueError('Source placement JSON changed while the flow was running')
    data = dict(data, routes={net: segments for net, segments in routed},
                metrics=metrics, validation=validation)
    placement.routing_stage = data.get('routing_stage', 'normal')
    destination.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.sa-stage-', dir=destination) as directory:
        staging = Path(directory)
        for clean, name in ((False, names[0]), (True, names[1])):
            render_svg(par, placement, comps, nets, comp_index, routed, metrics,
                       staging / name, clean=clean,
                       structs=(data.get('layout_evidence', {}).get('structures', [])
                                if data.get('structure_display') == 'validated' else data.get('structs', [])),
                       validation=validation)
        write_json(staging / names[2], data)
        _check_source(source, expected_hash)
        for path, expected in (input_hashes or {}).items():
            if hashlib.sha256(Path(path).read_bytes()).hexdigest() != expected:
                raise ValueError('Source placement JSON changed while the flow was running')
        for name in names:
            os.replace(staging / name, destination / name)
    # A successful rerun supersedes only the diagnostic generated by this tool.
    if diagnostic_path.is_file():
        diagnostic_path.unlink()
    print(f'Final: {metrics}', flush=True)
    print(f"Router: {validation.get('router', 'orthogonal-a-star')}; "
          f"seconds={validation.get('routing_seconds', 0):.3f}", flush=True)
    for name in names:
        print(f'Wrote {destination / name}', flush=True)
    if net_labels == 'auto':
        # This optional view runs only after the original successful artifacts
        # are saved.  Display failures cannot replace their validation/Q.
        try:
            from netlist2schematic.plugins.net_labels.net_labels import generate
            view_result = generate(destination/names[2], out_dir=destination/'net-labels')
            plugin_diagnostics = destination/'net-labels'/'plugin-diagnostics.json'
            if plugin_diagnostics.is_file():
                plugin_diagnostics.unlink()
            print(f"Net-label view: {view_result['view']['status']}; "
                  f"{view_result['artifacts']['json']}", flush=True)
        except (ValueError, OSError, KeyError, TypeError) as exc:
            write_json(destination/'net-labels'/'plugin-diagnostics.json', {
                'status': 'failed', 'source_placement': str(destination/names[2]),
                'error': str(exc), 'full_route_result_preserved': True})
            print(f'Net-label view failed; full routes preserved: {exc}', flush=True)
    if power_rails == 'auto':
        # Independent extra view after native verification and shortening.
        # A failed/unchanged view never modifies the native files or scoring.
        try:
            from netlist2schematic.plugins.power_rails.power_rails import generate
            result = generate(destination/names[2], out_dir=destination/'power-rails')
            plugin_diagnostics = destination/'power-rails'/'plugin-diagnostics.json'
            if plugin_diagnostics.is_file():
                plugin_diagnostics.unlink()
            print(f"Shared VDD view: {result['view']['status']}; {result['artifacts']['json']}", flush=True)
        except (ValueError, OSError, KeyError, TypeError) as exc:
            write_json(destination/'power-rails'/'plugin-diagnostics.json', {
                'status': 'failed', 'source_placement': str(destination/names[2]),
                'error': str(exc), 'native_result_preserved': True})
            print(f'Shared VDD view failed; original preserved: {exc}', flush=True)
    display = {'status':'off', 'primary_svg':str(destination/names[1])}
    if formal_output == 'auto':
        # Last, independent publication step; never feeds back into placement,
        # routing, candidate comparison, shortening, or native artifact saving.
        try:
            from netlist2schematic.plugins.formal_output.formal_output import generate
            rail_seconds = min(5., diagram_budget.remaining(2.)) if diagram_budget else 5.
            result = generate(destination/names[2], out_dir=destination/'formal',
                              power_rails=formal_power_rails, rail_seconds=rail_seconds)
            # A stable, obvious delivery path; the replayable fingerprinted
            # record remains authoritative for independent formal redrawing.
            primary = destination/(base+'-formal.svg')
            if primary.resolve() in {Path(p).resolve() for p in protected_paths}:
                raise ValueError('Formal output must differ from protected input files')
            with tempfile.TemporaryDirectory(prefix='.formal-delivery-', dir=destination) as temporary:
                staged = Path(temporary)/primary.name
                staged.write_bytes(Path(result['artifacts']['svg']).read_bytes())
                os.replace(staged, primary)
            display = dict(status='valid', primary_svg=str(primary),
                record=result['artifacts']['json'], svg_sha256=result['svg_sha256'],
                style_version=result['style_version'])
            plugin_diagnostics = destination/'formal'/'plugin-diagnostics.json'
            if plugin_diagnostics.is_file():
                plugin_diagnostics.unlink()
            print(f"Formal SVG: {primary}", flush=True)
        except (ValueError, OSError, KeyError, TypeError) as exc:
            write_json(destination/'formal'/'plugin-diagnostics.json', {
                'status':'failed', 'source_placement':str(destination/names[2]),
                'error':str(exc), 'native_result_preserved':True})
            display.update(status='failed', error=str(exc))
            print(f'Formal output failed; native result preserved: {exc}', flush=True)
    # Keep the native placement immutable after the display plugin hashes it.
    # This separate delivery record points at the primary file for this run.
    write_json(destination/'flow-result.json', dict(format='schematic-flow-result-v1',
        native_placement=str(destination/names[2]),
        native_sha256=hashlib.sha256((destination/names[2]).read_bytes()).hexdigest(),
        native_valid=validation['valid'], display=display,
        time_budget=diagram_budget.snapshot() if diagram_budget else data.get('time_budget')))
    return data


def reroute_placement(jpath, out_dir=None, analog_canvas_root=None, routing_options=None,
                      *, local_rescue=None, rescue_seconds=60,
                      simplify_routes='safe', simplify_seconds=5,presentation=None, net_labels='off',
                      route_tradeoff='strict', power_rails='off', formal_output='off', formal_power_rails='auto'):
    _validate_formal_options(formal_output, formal_power_rails)
    rescue_policy = _rescue_policy(local_rescue, False)
    _validate_rescue_seconds(rescue_seconds)
    _validate_simplification(simplify_routes, simplify_seconds)
    _validate_route_tradeoff(route_tradeoff)
    source_json = Path(jpath).expanduser().resolve()
    data, source, par, placement, comps, nets, comp_index = load_placement(
        source_json, analog_canvas_root=analog_canvas_root)
    base = source_json.stem.removesuffix('-placement')
    destination = (Path(out_dir).expanduser().resolve() if out_dir else
                   ROOT / 'output' / f'{base}-rerouted')
    metadata = {key: value for key, value in data.items()
                if key not in ('routes', 'metrics', 'validation')}
    metadata.update(source_netlist=str(source), analog_canvas_root=str(resource_root()),
                    rerouted_from=str(source_json))
    if presentation is not None:
        if presentation not in ('legacy','clean'):raise ValueError('presentation must be legacy or clean')
        metadata['presentation']={'style':presentation}
    options = routing_options or saved_routing_options(data)
    source_hash = hashlib.sha256(source.read_bytes()).hexdigest()
    routed_result = None
    if is_bus_layout(data):
        from netlist2schematic.recovery.fallback_bus import reroute_fallback
        routed_result = reroute_fallback(par, placement, comps, nets, comp_index, metadata,
                                          routing_options=options, deadline=perf_counter() + 60)
    elif rescue_policy == 'auto' and rescue_seconds > 0:
        _, diagnostic_path = _output_targets(base, data.get('mode', 'layered'), destination,
                                             {source, source_json})
        stages = []
        started = perf_counter()
        try:
            routed_result = final_route(par, nets, placement, comp_index, options=options)
        except ROUTING_FAILURES as exc:
            if getattr(exc, 'diagnostics', {}).get('reason') == 'power_connections':
                raise
            _check_source(source, source_hash)
            stages.append(_failed_stage('normal', exc, perf_counter() - started))
            # These coordinates are the entire recovery boundary: fixed
            # rerouting never invokes spacing or constructive relayout.
            context = deepcopy((placement, comps, nets, comp_index, metadata))
            result = _try_local_rescue(context, getattr(exc, '_rescue_context', None),
                                       options, rescue_policy, rescue_seconds, stages)
            _check_source(source, source_hash)
            if result is None:
                failure = RoutingFailure('No verified fixed-placement route completed',
                    {'reason': 'recovery_failed', 'stages': deepcopy(stages)})
                _record_failure(failure, diagnostic_path, source)
                raise failure from exc
            placement, comps, nets, comp_index, metadata, routed_result = result
            metadata['recovery'] = {'policy': 'off', 'local_rescue': rescue_policy,
                                    'rescue_seconds': rescue_seconds, 'stages': stages}
        else:
            _check_source(source, source_hash)
            stages.append(_valid_stage('normal',
                (placement, comps, nets, comp_index, metadata, routed_result),
                perf_counter() - started))
            metadata['routing_stage'] = 'normal'
            metadata['recovery'] = {'policy': 'off', 'local_rescue': rescue_policy,
                                    'rescue_seconds': rescue_seconds, 'stages': stages}
    return _finish(metadata, par, placement, comps, nets, comp_index, base, destination,
                   protected_paths={source, source_json},
                   options=options, routed_result=routed_result,
                   simplify_routes=simplify_routes, simplify_seconds=simplify_seconds,
                   net_labels=net_labels, route_tradeoff=route_tradeoff,
                   **({'power_rails':power_rails} if power_rails != 'off' else {}),
                   **({'formal_output':formal_output, 'formal_power_rails':formal_power_rails} if formal_output != 'off' else {}))


def simplify_placement(jpath, out_dir=None, analog_canvas_root=None, routing_options=None,
                       *, simplify_routes='safe', simplify_seconds=5,presentation=None, net_labels='off',
                       route_tradeoff='strict', power_rails='off', formal_output='off', formal_power_rails='auto'):
    """Validate and simplify saved wires without invoking any layout/router."""
    _validate_formal_options(formal_output, formal_power_rails)
    _validate_simplification(simplify_routes, simplify_seconds)
    _validate_route_tradeoff(route_tradeoff)
    source_json = Path(jpath).expanduser().resolve()
    original_hash = hashlib.sha256(source_json.read_bytes()).hexdigest()
    data, source, par, placement, comps, nets, comp_index = load_placement(
        source_json, analog_canvas_root=analog_canvas_root)
    if 'routes' not in data or not isinstance(data['routes'], dict):
        raise ValueError('--simplify-placement requires a saved routes object')
    base = source_json.stem.removesuffix('-placement')
    destination = (Path(out_dir).expanduser().resolve() if out_dir else
                   ROOT / 'output' / f'{base}-simplified')
    _, diagnostic_path = _output_targets(base, data.get('mode', 'layered'), destination,
                                         {source, source_json})
    options = routing_options or saved_routing_options(data)
    try:
        for net, segments in data['routes'].items():
            if not isinstance(segments, list):
                raise ValueError(f'Saved routes for {net} must be a list of segments')
        routed_result = validate_final_routes(par, nets, placement, comp_index,
            list(sorted(data['routes'].items())), options=options)
    except (TypeError, IndexError) as exc:
        raise ValueError('Malformed saved routes') from exc
    except ValueError as exc:
        _record_failure(exc, diagnostic_path, source)
        raise
    routed, metrics, checked = routed_result
    validation = deepcopy(data.get('validation', {}))
    original_router = validation.get('router')
    validation.update(checked)
    if original_router is not None:
        validation['router'] = original_router
    metadata = {key: deepcopy(value) for key, value in data.items()
                if key not in ('routes', 'metrics', 'validation')}
    metadata.update(source_netlist=str(source), analog_canvas_root=str(resource_root()),
                    simplified_from=str(source_json))
    if presentation is not None:
        if presentation not in ('legacy','clean'):raise ValueError('presentation must be legacy or clean')
        metadata['presentation']={'style':presentation}
    return _finish(metadata, par, placement, comps, nets, comp_index, base, destination,
                   protected_paths={source, source_json}, options=options,
                   routed_result=(routed, metrics, validation),
                   simplify_routes=simplify_routes, simplify_seconds=simplify_seconds,
                   allow_verified_replay=True, input_hashes={source_json: original_hash},
                   net_labels=net_labels, route_tradeoff=route_tradeoff,
                   **({'power_rails':power_rails} if power_rails != 'off' else {}),
                   **({'formal_output':formal_output, 'formal_power_rails':formal_power_rails} if formal_output != 'off' else {}))


def main(argv=None, default_mode='layered'):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('netlist', nargs='?', help='SPICE input file (.cir/.sp/.spi)')
    parser.add_argument('--reroute-placement', help='Reuse saved coordinates; skip SA and reroute')
    parser.add_argument('--simplify-placement', help='Validate and simplify saved routes; no SA or A*')
    parser.add_argument('--mode', choices=('baseline', 'layered'), default=default_mode)
    parser.add_argument('--layout-style', choices=('structured', 'legacy'), default='structured')
    parser.add_argument('--passive-layout', choices=('flexible', 'fixed'), default='flexible',
                        help='Passive mobility for new structured candidates; saved coordinates are preserved')
    parser.add_argument('--symmetry-layout', choices=('auto', 'off'), default='off',
                        help='Device-only symmetry for new structured candidates 2/3 (default: off); saved coordinates are preserved')
    parser.add_argument('--structure-layout', choices=('auto', 'off'), default='off',
                        help='Role-aware structure layout for new candidates 2/3 (default: off)')
    parser.add_argument('--region-layout', choices=('auto', 'off'), default='off',
                        help='Experimental functional-region layout for candidates 2/3 (default: off)')
    parser.add_argument('--readability-layout', choices=('auto', 'off'), default='off',
                        help='Experimental passive/source organization and compaction for candidates 2/3')
    parser.add_argument('--readability-phase', type=int, choices=(2, 3, 4, 5), default=5,
                        help='Replay an independent readability rollout phase')
    parser.add_argument('--attachment-layout', choices=('off', 'passive', 'all'), default='off',
                        help='Joint host/attachment placement in candidates 2/3; all also places source devices')
    parser.add_argument('--column-layout', choices=('off', 'auto'), default=None,
                        help='Conduction columns in candidates 2/3; default auto for new structured layouts, off for saved/legacy/other layout experiments')
    parser.add_argument('--branch-layout', choices=('off', 'auto'), default=None,
                        help='Topology-based columns and regions before SA in candidates 2/3, all sizes; default auto for new structured layouts with columns, off for saved/legacy/other layout experiments')
    parser.add_argument('--passive-embedding', choices=('off', 'auto'), default='off',
                        help='Try one reversible passive-only layout/routing improvement after a legal result; default off')
    parser.add_argument('--passive-skeleton',choices=('off','auto'),default=None,
                        help='Active-first passive modules; default auto. Finish independent 2/3 pipelines, compare valid drawings; only then try 1 if both fail')
    parser.add_argument('--structure-phase', type=int, choices=(1, 2, 3), default=3,
                        help='Replay a structure rollout phase; ignored when structure-layout is off')
    parser.add_argument('--time-seconds', type=float, default=DEFAULT_SECONDS,
                        help='Outer per-diagram safety limit (default 720); independent candidate stage caps still apply; 0 disables this outer limit')
    parser.add_argument('--quality-seconds', type=float, default=None,
                        help='Normal layout/SA/routing seconds per candidate (default 120)')
    parser.add_argument('--repair-seconds', type=float, default=REPAIR_SECONDS,
                        help='Additional original-pose repair seconds per candidate (default 30; 0 skips)')
    parser.add_argument('--candidate-budget',choices=('sequential','reserved'),default='sequential',
                        help='Cutoff policy for the old non-skeleton path; default skeleton flow uses independent per-candidate budgets')
    parser.add_argument('--port-preflight',choices=('off','repair'),default=None,
                        help='Repair fixed-port/marker conflicts before routing; default: repair for netlists, off for saved layouts')
    parser.add_argument('--presentation',choices=('legacy','clean'),
                        help='Clean publication labels and bounds; default keeps saved or legacy style')
    parser.add_argument('--net-labels', choices=('off', 'auto'), default='off',
                        help='Optional extra net-label view after verified full routes (default: off)')
    parser.add_argument('--power-rails', choices=('off', 'auto'), default='off',
                        help='Extra verified local shared-VDD view; original artifacts preserved (default: off)')
    parser.add_argument('--formal-output', choices=('off', 'auto'), default='auto',
                        help='Publication SVG with nearby labels and shared VDD (default auto; off keeps native views)')
    parser.add_argument('--formal-power-rails', choices=('auto', 'off'), default='auto',
                        help='VDD merging inside formal output; off keeps the original supply markers')
    parser.add_argument('--candidate-id',
                        help='Replay candidate 1, 2 or 3; 0 explicitly runs the legacy reference')
    parser.add_argument('--fallback', choices=('auto', 'off', 'only'),
                        help='Default: auto for netlists, off for candidate replay')
    parser.add_argument('--local-rescue', choices=('auto', 'off'),
                        help='Failure-only local routing; defaults to fallback policy, off for saved rerouting')
    parser.add_argument('--rescue-seconds', type=float, default=None,
                        help='Additional local-rescue seconds per candidate (default 30)')
    parser.add_argument('--simplify-routes', choices=('safe', 'off'), default='safe')
    parser.add_argument('--route-tradeoff', choices=('strict', 'balanced'), default='strict',
                        help='Allow at most two sparse extra crossings for substantial shortening; default strict')
    from netlist2schematic.postprocess.simplify_budget import parse_simplify_seconds
    parser.add_argument('--simplify-seconds', type=parse_simplify_seconds, default=5,
                        help='Fixed non-negative seconds, or auto (5-30s); default: 5')
    parser.add_argument('--spacing-scale', type=float, default=1.5)
    parser.add_argument('--spacing-seconds', type=float, default=SPACING_SECONDS,
                        help='Additional spacing retry seconds per candidate (default 30)')
    parser.add_argument('--fallback-seconds', type=float, default=60)
    parser.add_argument('--iterations', type=int, default=20000)
    parser.add_argument('--seed', type=int, default=20261029)
    parser.add_argument('--out-dir', help='Output directory (default: project/output/<netlist label>)')
    parser.add_argument('--cell', help='Explicit .subckt name; no recursive expansion')
    parser.add_argument('--analog-canvas-root', help='Read-only original project directory')
    args = parser.parse_args(argv)
    if args.port_preflight is None:
        # Saved-layout operations preserve coordinates; their implicit policy
        # must not inherit the new-layout repair default.
        args.port_preflight = ('off' if args.reroute_placement or args.simplify_placement
                               else DEFAULT_PORT_PREFLIGHT)
    try:
        from netlist2schematic.flow.diagram_budget import validate_seconds
        validate_seconds(args.time_seconds)
        _validate_region_policy(args.region_layout, args.structure_layout, args.symmetry_layout)
        _validate_readability_policy(args.readability_layout, args.readability_phase,
                                     args.region_layout, args.structure_layout, args.symmetry_layout)
        _validate_attachment_policy(args.attachment_layout, mode=args.mode, layout_style=args.layout_style,
            passive_layout=args.passive_layout, readability=args.readability_layout,
            region=args.region_layout, structure=args.structure_layout, symmetry=args.symmetry_layout)
        args.column_layout = _resolve_column_policy(args.column_layout, args.mode, args.layout_style, args.structure_layout,
            args.symmetry_layout, args.region_layout, args.readability_layout, args.attachment_layout,
            saved=bool(args.simplify_placement or args.reroute_placement))
        args.branch_layout = _resolve_branch_policy(args.branch_layout, args.mode, args.layout_style, args.column_layout,
            args.structure_layout, args.symmetry_layout, args.region_layout, args.readability_layout, args.attachment_layout,
            saved=bool(args.simplify_placement or args.reroute_placement))
        _validate_passive_embedding(args.passive_embedding, args.mode, args.layout_style, args.passive_layout,
            args.structure_layout, args.symmetry_layout, args.region_layout, args.readability_layout, args.attachment_layout)
        args.passive_skeleton = _resolve_skeleton_policy(args.passive_skeleton,
            args.mode, args.layout_style, args.passive_layout, args.structure_layout,
            args.symmetry_layout, args.region_layout, args.readability_layout,
            args.attachment_layout, args.passive_embedding,
            saved=bool(args.simplify_placement or args.reroute_placement))
        _validate_passive_skeleton(args.passive_skeleton,args.mode,args.layout_style,args.passive_layout,
            args.structure_layout,args.symmetry_layout,args.region_layout,args.readability_layout,args.attachment_layout,args.passive_embedding)
        if args.passive_skeleton!='off' and (args.simplify_placement or args.reroute_placement):
            parser.error('saved-layout operations preserve coordinates; they cannot request passive skeleton layout')
        if args.passive_embedding != 'off' and (args.simplify_placement or args.reroute_placement):
            parser.error('saved-layout operations preserve coordinates; they cannot request passive embedding')
        if args.column_layout != 'off' and (args.simplify_placement or args.reroute_placement):
            parser.error('saved-layout operations preserve coordinates; they cannot request column layout')
        if sum(map(bool, (args.netlist, args.reroute_placement, args.simplify_placement))) != 1:
            parser.error('provide exactly one netlist, --reroute-placement JSON or --simplify-placement JSON')
        if args.simplify_placement:
            if args.attachment_layout != 'off':
                parser.error('--simplify-placement preserves coordinates; it cannot request attachment layout')
            if args.readability_layout != 'off':
                parser.error('--simplify-placement preserves coordinates; it cannot request readability layout')
            if args.region_layout != 'off':
                parser.error('--simplify-placement preserves coordinates; it cannot request region layout')
            if args.fallback in ('auto', 'only') or args.local_rescue == 'auto':
                parser.error('--simplify-placement only uses saved routes; it cannot request recovery')
            if args.port_preflight!='off':parser.error('saved coordinates cannot request port repair')
            simplify_placement(args.simplify_placement, out_dir=args.out_dir,
                               analog_canvas_root=args.analog_canvas_root,
                               simplify_routes=args.simplify_routes, simplify_seconds=args.simplify_seconds,
                               net_labels=args.net_labels, route_tradeoff=args.route_tradeoff,
                               **({'power_rails':args.power_rails} if args.power_rails != 'off' else {}),
                               **{'formal_output':args.formal_output, 'formal_power_rails':args.formal_power_rails},
                               **({'presentation':args.presentation} if args.presentation is not None else {}))
        elif args.reroute_placement:
            if args.attachment_layout != 'off':
                parser.error('--reroute-placement preserves coordinates; it cannot request attachment layout')
            if args.readability_layout != 'off':
                parser.error('--reroute-placement preserves coordinates; it cannot request readability layout')
            if args.region_layout != 'off':
                parser.error('--reroute-placement preserves coordinates; it cannot request region layout')
            if args.fallback in ('auto', 'only'):
                parser.error('--reroute-placement preserves coordinates; it cannot request fallback relayout')
            if args.port_preflight!='off':parser.error('saved coordinates cannot request port repair')
            reroute_placement(args.reroute_placement, out_dir=args.out_dir,
                              analog_canvas_root=args.analog_canvas_root,
                              local_rescue=args.local_rescue, rescue_seconds=(15. if args.rescue_seconds is None else args.rescue_seconds),
                              simplify_routes=args.simplify_routes, simplify_seconds=args.simplify_seconds,
                              net_labels=args.net_labels, route_tradeoff=args.route_tradeoff,
                              **({'power_rails':args.power_rails} if args.power_rails != 'off' else {}),
                              **{'formal_output':args.formal_output, 'formal_power_rails':args.formal_power_rails},
                              **({'presentation':args.presentation} if args.presentation is not None else {}))
        else:
            run(args.netlist, mode=args.mode, iterations=args.iterations, seed=args.seed,
                out_dir=args.out_dir, cell=args.cell, analog_canvas_root=args.analog_canvas_root,
                layout_style=args.layout_style, quality_seconds=args.quality_seconds, candidate_id=args.candidate_id,
                time_seconds=args.time_seconds,
                passive_layout=args.passive_layout,
                symmetry_layout=args.symmetry_layout,
                structure_layout=args.structure_layout,
                region_layout=args.region_layout,
                readability_layout=args.readability_layout, readability_phase=args.readability_phase,
                attachment_layout=args.attachment_layout,
                column_layout=args.column_layout,
                branch_layout=args.branch_layout,
                **({'passive_embedding':args.passive_embedding} if args.passive_embedding != 'off' else {}),
                passive_skeleton=args.passive_skeleton,
                structure_phase=args.structure_phase,
                candidate_budget=args.candidate_budget,port_preflight=args.port_preflight,
                presentation=args.presentation or 'legacy',
                fallback=args.fallback, spacing_scale=args.spacing_scale,
                spacing_seconds=args.spacing_seconds, fallback_seconds=args.fallback_seconds,
                repair_seconds=args.repair_seconds,
                local_rescue=args.local_rescue, rescue_seconds=args.rescue_seconds,
                simplify_routes=args.simplify_routes, simplify_seconds=args.simplify_seconds,
                net_labels=args.net_labels, route_tradeoff=args.route_tradeoff,
                **({'power_rails':args.power_rails} if args.power_rails != 'off' else {}),
                **{'formal_output':args.formal_output, 'formal_power_rails':args.formal_power_rails})
    except (ValueError, OSError, KeyError) as exc:
        parser.exit(2, f'Error: {exc}\n')
    return 0


if __name__ == '__main__':
    from netlist2schematic.flow.process_budget import command_main
    sys.exit(command_main(main, ROOT / "run_flow.py"))
