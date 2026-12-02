"""Black-box amplifier feedback consumes real ports without a transistor row."""
from contextlib import redirect_stdout
from copy import deepcopy
import io
from pathlib import Path
import tempfile
from time import perf_counter
import unittest
from unittest.mock import patch

from tests.test_passive_placement import amplifier, base_placement, mos, resistor
from tests.test_series_alignment import PAR
from netlist2schematic.plugins.passive_skeleton import opamp_modules as opamp
from netlist2schematic.plugins.passive_skeleton.plan import compile_plan
from netlist2schematic.plugins.passive_skeleton.module_connections import rebase_after_axis_expansion
from netlist2schematic.plugins.preflight.placement_preflight import _static_faults
from netlist2schematic.routing.routing_rules import RoutingOptions
from netlist2schematic.routing.sa_routing import final_route

OPTIONS = RoutingOptions(crossing_cost=150, bend_cost=15)


def fixture(*, orientation=0, extra=None):
    devices = {'amp': amplifier('reference', 'sense'),
               'cap': resistor('sense', 'out', 'C'),
               'feedback': resistor('sense', 'out'),
               'input': resistor('reference', 'external')}
    cells = dict(amp=(3, 3), cap=(2, 5), feedback=(3, 5), input=(3, 1))
    if extra:
        for k, (name, value) in enumerate(extra.items()):
            devices[name] = value
            cells[name] = (5, k+1)
    pl, cs, ns, ix = base_placement(devices, cells,
        dict(amp=orientation, cap=1, feedback=1, input=1))
    plan = compile_plan(PAR, devices, cs, ns, [])
    return devices, pl, cs, ns, ix, plan


def refine(model, **kwargs):
    _, pl, cs, ns, ix, plan = model
    return opamp.refine_opamp_modules(PAR, pl, cs, ns, ix, plan, OPTIONS, **kwargs)


def shape(pl):
    return (tuple(pl.cell_of), tuple(pl.orient), tuple(pl.column_x), tuple(pl.row_y),
            tuple(pl.pos_of(i) for i in range(len(pl.comps))), deepcopy(pl.comp_at))


class OpampPortModuleTests(unittest.TestCase):
    def test_parallel_feedback_and_terminal_align_without_transistor_skeleton(self):
        model = fixture()
        _, original, cs, ns, ix, plan = model
        self.assertFalse(plan['applicable'])
        before = shape(original)
        changed, report = refine(model)
        self.assertTrue(report['applied'])
        self.assertEqual({row['kind'] for row in report['actions']}, {'feedback', 'terminal'})
        self.assertEqual(shape(original), before)
        self.assertEqual(original.pos_of(ix['amp']), changed.pos_of(ix['amp']))
        self.assertEqual(original.orient[ix['amp']], changed.orient[ix['amp']])
        self.assertEqual(original.cell_of, changed.cell_of)
        self.assertEqual(original.column_x, changed.column_x)
        self.assertEqual(original.row_y, changed.row_y)
        self.assertEqual(changed.pin_world(ix['amp'], 'IN+')[1], changed.pin_world(ix['input'], '1')[1])
        self.assertEqual(changed.pos_of(ix['cap'])[0], changed.pos_of(ix['feedback'])[0])
        self.assertLess(changed.pos_of(ix['feedback'])[1], changed.pos_of(ix['amp'])[1])
        self.assertTrue(all(row['after']['direction_errors'] == 0 for row in report['modules']))
        result = final_route(PAR, ns, changed, ix, options=OPTIONS, deadline=perf_counter()+5)
        self.assertTrue(result[2]['valid'])
        self.assertEqual(result[1]['crossings'], 0)

    def test_all_four_amplifier_orientations_use_actual_pins(self):
        for orient in range(4):
            with self.subTest(orientation=orient):
                model = fixture(orientation=orient)
                _, original, cs, ns, ix, plan = model
                changed, report = refine(model)
                self.assertTrue(report['applied'])
                self.assertEqual(changed.orient[ix['amp']], orient)
                accepted = [r for r in report['modules'] if r['accepted']]
                self.assertEqual(len(accepted), 2)
                self.assertTrue(all(r['after']['alignment_error'] == 0 for r in accepted))
                self.assertTrue(all(r['after']['direction_errors'] == 0 for r in accepted))
                self.assertEqual(_static_faults(PAR, changed, ns, ix, OPTIONS, None)['count'], 0)
                self.assertTrue(final_route(PAR, ns, changed, ix, options=OPTIONS,
                                           deadline=perf_counter()+5)[2]['valid'])

    def test_renaming_reordering_and_translation_preserve_topological_result(self):
        original = fixture()
        result, _ = refine(original)
        devices, pl, cs, ns, ix, plan = original
        names = {n:'X'+str(99-i) for i, n in enumerate(devices)}
        node_names = {n:'node'+str(88-i) for i, n in enumerate(sorted(ns)) if n != '0'}
        renamed = {}
        for name in reversed(list(devices)):
            d = deepcopy(devices[name])
            for field in ('a', 'b', 'op', 'on', 'ip', 'in'):
                if field in d:
                    d[field] = node_names.get(d[field], d[field])
            renamed[names[name]] = d
        second, ds, nodes, idx = base_placement(renamed,
            {names[n]:pl.cell_of[ix[n]] for n in devices},
            {names[n]:pl.orient[ix[n]] for n in devices})
        second.column_x = [v+200 for v in second.column_x]
        second.row_y = [v+400 for v in second.row_y]
        new_plan = compile_plan(PAR, renamed, ds, nodes, [])
        changed, report = refine((renamed, second, ds, nodes, idx, new_plan))
        self.assertTrue(report['applied'])
        for name in devices:
            expected = result.pos_of(ix[name])
            actual = changed.pos_of(idx[names[name]])
            self.assertEqual(actual, (expected[0]+200, expected[1]+400))
            self.assertEqual(changed.orient[idx[names[name]]], result.orient[ix[name]])

    def test_parallel_series_tree_keeps_internal_node_and_polarity(self):
        devices = {'amp': amplifier('ref', 'sense'), 'first': resistor('out', 'middle'),
                   'second': resistor('middle', 'sense', 'D'), 'ac': resistor('out', 'sense', 'C')}
        pl, cs, ns, ix = base_placement(devices,
            dict(amp=(3, 2), first=(1, 5), second=(2, 5), ac=(3, 5)))
        plan = compile_plan(PAR, devices, cs, ns, [])
        changed, report = refine((devices, pl, cs, ns, ix, plan))
        self.assertTrue(report['applied'])
        self.assertEqual(changed.comps, cs)
        result = final_route(PAR, ns, changed, ix, options=OPTIONS, deadline=perf_counter()+5)
        self.assertTrue(result[2]['valid'])
        self.assertIn('middle', dict(result[0]))

    def test_mixed_circuit_preserves_transistors_and_unrelated_guests(self):
        model = fixture(extra=dict(m=mos('mout', 'mg'), r=resistor('mout', '0')))
        _, original, cs, ns, ix, _ = model
        changed, report = refine(model)
        self.assertTrue(report['applied'])
        for n in ('amp', 'm', 'r'):
            self.assertEqual(changed.pos_of(ix[n]), original.pos_of(ix[n]))
            self.assertEqual(changed.orient[ix[n]], original.orient[ix[n]])
        self.assertEqual(changed.cell_of, original.cell_of)

    def test_fixed_guest_skips_whole_module_and_preserves_other_improvement(self):
        for fixed in ({'cap'}, {1}):
            with self.subTest(fixed=fixed):
                model = fixture()
                model[1].fixed = fixed
                changed, report = refine(model)
                self.assertEqual(report['skipped'][0]['reason'], 'fixed_guest')
                for n in ('cap', 'feedback'):
                    i = model[4][n]
                    self.assertEqual(changed.pos_of(i), model[1].pos_of(i))
                    self.assertEqual(changed.orient[i], model[1].orient[i])
                self.assertTrue(report['applied'])

    def test_shared_input_or_output_does_not_create_false_feedback_owner(self):
        for extra in ({'another': amplifier('reference', 'sense')},
                      {'transistor': mos('out', 'control')}):
            model = fixture(extra=extra)
            found, skipped = opamp.discover(model[-1], model[2], model[4])
            self.assertFalse(any(r['kind'] == 'feedback' for r in found))
            self.assertIn('no_unique_local_port_ownership', {r['reason'] for r in skipped})

    def test_separate_loops_sharing_output_keep_their_existing_lanes(self):
        devices = dict(amp=amplifier('positive', 'negative'),
                       upper=resistor('out', 'negative'),
                       lower=resistor('out', 'series', 'C'),
                       tail=resistor('series', 'positive'))
        pl, cs, ns, ix = base_placement(devices,
            dict(amp=(2, 2), upper=(1, 2), lower=(3, 2), tail=(3, 1)))
        plan = compile_plan(PAR, devices, cs, ns, [])
        found, skipped = opamp.discover(plan, cs, ix)
        self.assertEqual(found, [])
        self.assertEqual({r['reason'] for r in skipped}, {'shared_feedback_port_requires_joint_plan'})
        changed, report = refine((devices, pl, cs, ns, ix, plan))
        self.assertIs(changed, pl)
        self.assertEqual(report['trials'], 0)

    def test_no_opamp_does_not_change_mos_or_pure_passive_path(self):
        for devices in ({'m':mos('out', 'in'), 'r':resistor('out', '0')},
                        {'r':resistor('in', 'middle'), 'c':resistor('middle', '0', 'C')}):
            pl, cs, ns, ix = base_placement(devices, {n:(1, k+1) for k, n in enumerate(devices)})
            plan = compile_plan(PAR, devices, cs, ns, [])
            changed, report = refine((devices, pl, cs, ns, ix, plan))
            self.assertIs(changed, pl)
            self.assertFalse(report['applied'])
            self.assertEqual(report['trials'], 0)

    def test_already_organized_module_is_stable(self):
        model = fixture()
        first, _ = refine(model)
        second, report = refine((model[0], first, *model[2:]))
        self.assertIs(first, second)
        self.assertFalse(report['applied'])

    def test_custom_disallowed_orientation_is_a_safe_skip(self):
        model = fixture()
        model[1].allowed_orientations = lambda i: ()
        changed, report = refine(model)
        self.assertIs(changed, model[1])
        self.assertFalse(report['applied'])
        self.assertEqual(report['trials'], 0)
        self.assertTrue(all(r['skip_reason'] == 'no_compatible_legal_template' for r in report['modules']))

    def test_trial_generation_never_calls_router(self):
        with patch('netlist2schematic.routing.sa_routing.final_route', side_effect=AssertionError('A* in placement')), \
             patch('netlist2schematic.routing.orthogonal_router.route_scene', side_effect=AssertionError('A* in placement')):
            self.assertTrue(refine(fixture())[1]['applied'])

    def test_static_collision_rolls_back_every_trial(self):
        model = fixture()
        before = shape(model[1])
        with patch.object(opamp, '_static_faults', return_value=dict(count=1, hard={'marker'}, violations=[])):
            result, report = refine(model)
        self.assertIs(result, model[1])
        self.assertEqual(shape(result), before)
        self.assertFalse(report['applied'])
        self.assertGreater(sum(r['rejections'].get('static_geometry', 0) for r in report['modules']), 0)

    def test_deadline_and_zero_trials_preserve_input(self):
        for kwargs, reason in ((dict(seconds=0), 'time_budget'), (dict(max_trials=0), 'trial_budget')):
            model = fixture()
            result, report = refine(model, **kwargs)
            self.assertIs(result, model[1])
            self.assertEqual(report['trials'], 0)
            self.assertEqual(report['stop_reason'], reason)

    def test_timeout_during_validation_cannot_commit_partial_trial(self):
        from netlist2schematic.routing.orthogonal_router import RoutingFailure
        model = fixture()
        with patch.object(opamp, 'check_guides', side_effect=RoutingFailure(
                'expired', {'reason':'quality_time_budget'})):
            result, report = refine(model)
        self.assertIs(result, model[1])
        self.assertFalse(report['applied'])
        self.assertEqual(report['stop_reason'], 'time_budget')

    def test_expansion_rebases_only_organized_modules(self):
        model = fixture(extra=dict(m=mos('mout', 'mg'), r=resistor('mout', '0')))
        original, report = refine(model)
        self.assertTrue(report['applied'])
        after = deepcopy(original)
        after.column_x = [x+40*k for k, x in enumerate(after.column_x)]
        unrelated = after.pos_of(model[4]['r'])
        rows = rebase_after_axis_expansion(original, after, model[4], model[-1])
        self.assertEqual(len(rows), 2)
        self.assertEqual(after.pos_of(model[4]['r']), unrelated)
        for row in rows:
            for name in row['members']:
                i = model[4][name]
                self.assertEqual(after.pos_of(i), tuple(original.pos_of(i)[k]+row['translation'][k] for k in (0, 1)))
        self.assertFalse(hasattr(after, 'passive_module_guides'))


class OpampFlowIntegrationTests(unittest.TestCase):
    def run_candidate(self, identifier, policy='auto'):
        from netlist2schematic.flow.aesthetic_flow import select_layout
        _, pl, cs, ns, ix, plan = fixture()
        metadata = dict(candidate_id=identifier, candidate_seed=123, layout_style='structured',
                        structs=[], passive_skeleton=dict(applied=False, plan=plan))
        with patch('netlist2schematic.layout.structured_placement.create_candidates',
                   return_value=iter([(pl, cs, ns, ix, metadata)])), redirect_stdout(io.StringIO()):
            return select_layout('unused.cir', iterations=0, candidate_id=str(identifier),
                                 quality_seconds=5, passive_skeleton=policy)

    def test_only_new_default_candidates_apply_port_refinement(self):
        for identifier, policy, expected in ((1, 'auto', False), (2, 'auto', True),
                                             (3, 'auto', True), (2, 'off', False)):
            with self.subTest(identifier=identifier, policy=policy):
                result = self.run_candidate(identifier, policy)
                self.assertEqual(result[4].get('opamp_attachments', {}).get('applied', False), expected)
                self.assertTrue(result[5][2]['valid'])

    def test_feedback_axis_change_keeps_existing_module_rigid(self):
        from netlist2schematic.flow.aesthetic_flow import select_layout
        rows = []
        for identifier in (2, 3):
            _, pl, cs, ns, ix, plan = fixture()
            rows.append((pl, cs, ns, ix, dict(candidate_id=identifier, layout_style='structured',
                structs=[], passive_skeleton=dict(applied=False, plan=plan))))
        # Make a feedback opportunity explicit without depending on whether
        # this small fixture naturally takes a long path in a particular run.
        details = dict(score=100, per_net={'out':dict(terminals=3, detour_factor=3, excess_detour=600)})
        with patch('netlist2schematic.layout.structured_placement.create_candidates', return_value=iter(rows)), \
                patch('netlist2schematic.layout.layout_quality.evaluate_quality', return_value=details), \
                redirect_stdout(io.StringIO()):
            result = select_layout('unused.cir', iterations=0, quality_seconds=5, passive_skeleton='auto')
        candidate = result[4]['quality']['candidates'][1]
        self.assertEqual(candidate['status'], 'valid')
        self.assertEqual(len(candidate['feedback']['opamp_module_rebase']), 2)
        self.assertTrue(result[5][2]['valid'])

    def test_saved_coordinates_restore_and_validate_without_reorganizing(self):
        from netlist2schematic.flow.run_flow import _finish, _saved_positions
        from netlist2schematic.common.sa_saved import load_placement
        from tools.run_dataset import verify
        result = self.run_candidate(2)
        pl, cs, ns, ix, metadata, routed = result
        with tempfile.TemporaryDirectory() as td, redirect_stdout(io.StringIO()):
            root = Path(td)
            source = root/'test.cir'
            source.write_text('Eamp out 0 reference sense 1e6\nCcap sense out 1p\n'
                              'Rfeedback sense out 1k\nRinput reference external 1k\n.end\n')
            # Saved fixture uses arbitrary IDs rather than SPICE prefixes;
            # map only IDs and keep the exact original topology and geometry.
            remap = dict(amp='Eamp', cap='Ccap', feedback='Rfeedback', input='Rinput')
            cs = deepcopy(cs)
            for c in cs:
                c['id'] = remap[c['id']]
            pl = deepcopy(pl)
            pl.comps = cs
            ns = {n:[(remap[c], p) for c, p in terminals] for n, terminals in ns.items()}
            ix = {c['id']:i for i, c in enumerate(cs)}
            payload = dict(source_netlist=str(source), layout_style='structured',
                           placement=_saved_positions(pl, cs),
                           layout_grid=dict(column_x=list(pl.column_x), row_y=list(pl.row_y)))
            _finish(payload, PAR, pl, cs, ns, ix, 'test', root,
                    options=OPTIONS, routed_result=routed, simplify_seconds=0, formal_output='off')
            saved = root/'test-placement.json'
            _, _, _, restored, _, _, _ = load_placement(saved)
            self.assertEqual([restored.pos_of(i) for i in range(len(cs))],
                             [pl.pos_of(i) for i in range(len(cs))])
            self.assertEqual(restored.orient, pl.orient)
            self.assertTrue(verify(saved)['independent_validation'])


if __name__ == '__main__':
    unittest.main()
