"""Real-pin columns work across polarity/family boundaries without moving cells."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
from unittest import TestCase, main
from unittest.mock import patch

from netlist2schematic.layout import column_pin_alignment as pins
from netlist2schematic.plugins.columns.column_layout import build_column_plan
from netlist2schematic.plugins.passive_skeleton.placement import make_frame
from netlist2schematic.routing.routing_rules import RoutingOptions
from tests.test_passive_placement import base_placement
from tests.test_series_alignment import device, PAR


def complementary(*, bjt=False):
    devices = dict(load=device('pnp' if bjt else 'pmos', 'join', 'bias', 'vdd'),
                   input=device('nmos', 'join', 'in', '0'))
    return base_placement(devices, dict(load=(0, 2), input=(1, 2)),
                          orientations=dict(load=1, input=0))


def stack():
    devices = dict(top=device('pnp', 'middle', 'vb', 'vdd'),
                   load=device('pnp', 'join', 'bias', 'middle'),
                   input=device('nmos', 'join', 'in', '0'))
    return base_placement(devices, dict(top=(0, 2), load=(1, 2), input=(2, 2)),
                          orientations=dict(top=1, load=1, input=0))


def refine(case, **kw):
    pl, comps, nets, index = case
    plan = build_column_plan(PAR, pl, comps, nets, index)
    return pins.refine_column_pins(PAR, pl, comps, nets, index, {},
                                  options=kw.pop('options', RoutingOptions()), plan=plan, **kw)


class ColumnPinAlignmentTests(TestCase):
    def test_complementary_drains_align_without_reorienting_or_changing_grid(self):
        case = complementary()
        original = deepcopy(case[0])
        pl, report = refine(case)
        data = report['layout_pin_alignment']
        self.assertTrue(data['applied'])
        self.assertEqual(data['before']['horizontal_error'], 20)
        self.assertEqual(data['current']['horizontal_error'], 0)
        for name in ('cell_of', 'orient', 'column_x', 'row_y', 'comp_at', 'row_of'):
            self.assertEqual(getattr(pl, name), getattr(original, name))
            self.assertEqual(getattr(case[0], name), getattr(original, name))
        self.assertFalse(hasattr(case[0], 'offset_x'))

    def test_mos_bjt_join_and_already_aligned_bjt_stack_move_atomically(self):
        case = stack()
        pl, data = refine(case)
        self.assertTrue(data['layout_pin_alignment']['applied'])
        self.assertEqual(data['layout_pin_alignment']['before']['horizontal_error'], 10)
        self.assertEqual(data['layout_pin_alignment']['current']['horizontal_error'], 0)
        index = case[3]
        self.assertEqual(pl.pin_world(index['top'], 'C')[0], pl.pin_world(index['load'], 'E')[0])
        self.assertEqual(pl.pin_world(index['load'], 'C')[0], pl.pin_world(index['input'], 'D')[0])

    def test_same_polarity_opposite_mirrors_can_refine_in_one_column(self):
        devices = dict(top=device('pmos', 'join', 'a', 'vdd'),
                       lower=device('pmos', 'bottom', 'b', 'join'))
        case = base_placement(devices, dict(top=(0, 1), lower=(1, 1)),
                              orientations=dict(top=1, lower=0))
        pl, data = refine(case)
        self.assertEqual(data['layout_pin_alignment']['current']['horizontal_error'], 0)
        self.assertEqual(pl.orient, case[0].orient)

    def test_source_fanout_and_control_only_links_do_not_make_a_column(self):
        devices = dict(a=device('nmos', 'd1', 'shared', '0'),
                       b=device('nmos', 'd2', 'shared', '0'))
        case = base_placement(devices, dict(a=(0, 1), b=(1, 1)), orientations=dict(a=0, b=1))
        pl, data = refine(case)
        self.assertIs(pl, case[0])
        self.assertEqual(data['layout_pin_alignment']['stop_reason'], 'no_resolved_column_connections')

    def test_distinct_logical_columns_are_not_pulled_together(self):
        case = complementary()
        case[0].cell_of[case[3]['input']] = (1, 3)
        case[0].set_state(case[0].cell_of, case[0].orient)
        pl, data = refine(case)
        self.assertIs(pl, case[0])
        self.assertEqual(data['layout_pin_alignment']['skipped'][0]['reason'], 'different_display_columns')

    def test_unrelated_device_offsets_and_rows_are_unchanged(self):
        devices = dict(load=device('pmos', 'join', 'bias', 'vdd'),
                       input=device('nmos', 'join', 'in', '0'),
                       other=device('nmos', 'other', 'other_g', '0'))
        case = base_placement(devices, dict(load=(0, 1), input=(1, 1), other=(1, 4)),
                              orientations=dict(load=1, input=0))
        pl, data = refine(case)
        self.assertTrue(data['layout_pin_alignment']['applied'])
        self.assertEqual(pl.pos_of(case[3]['other']), case[0].pos_of(case[3]['other']))

    def test_fixed_member_anchors_entire_axis(self):
        case = complementary()
        case[0].fixed = {case[3]['load']}
        pl, data = refine(case)
        self.assertEqual(data['layout_pin_alignment']['current']['horizontal_error'], 0)
        self.assertEqual(pl.pos_of(case[3]['load']), case[0].pos_of(case[3]['load']))

    def test_conflicting_fixed_members_are_not_moved(self):
        case = complementary()
        case[0].fixed = set(case[3])
        pl, data = refine(case)
        self.assertIs(pl, case[0])
        self.assertFalse(data['layout_pin_alignment']['applied'])

    def test_cannot_cross_column_midpoint_even_to_reach_fixed_pin(self):
        case = complementary()
        case[0].fixed = {case[3]['load']}
        case[0].column_x = [100+20*i for i in range(case[0].cols)]
        pl, data = refine(case)
        self.assertIs(pl, case[0])
        self.assertFalse(data['layout_pin_alignment']['applied'])

    def test_geometry_rejection_restores_offsets_without_mutating_input(self):
        case = complementary()
        def check(par, pl, *args):
            bad = int(any(getattr(pl, 'offset_x', ())))
            return dict(count=bad, hard=0)
        with patch('netlist2schematic.plugins.preflight.placement_preflight._static_faults', side_effect=check):
            pl, data = refine(case)
        self.assertIs(pl, case[0])
        self.assertGreater(data['layout_pin_alignment']['rejections']['static_geometry'], 0)

    def test_unsafe_original_is_never_silently_accepted(self):
        case = complementary()
        with patch('netlist2schematic.plugins.preflight.placement_preflight._static_faults',
                   return_value=dict(count=1, hard=0)):
            pl, data = refine(case)
        self.assertIs(pl, case[0])
        self.assertEqual(data['layout_pin_alignment']['stop_reason'], 'unsafe_initial_geometry')

    def test_timeout_and_trial_limit_do_not_publish_a_partial_stack(self):
        case = stack()
        for kw, reason in ((dict(seconds=0), 'time_budget'), (dict(max_trials=0), 'trial_limit'),
                           (dict(deadline=0), 'time_budget')):
            with self.subTest(kw=kw):
                pl, data = refine(case, **kw)
                self.assertIs(pl, case[0])
                self.assertEqual(data['layout_pin_alignment']['stop_reason'], reason)
        pl, data = refine(case, max_trials=1)
        self.assertLessEqual(data['layout_pin_alignment']['trials'], 1)
        self.assertEqual(pl.cell_of, case[0].cell_of)

    def test_idempotent_and_deterministic(self):
        case = complementary()
        a, da = refine(case)
        b, db = refine(case)
        self.assertEqual(a.offset_x, b.offset_x)
        self.assertEqual(da['layout_pin_alignment']['actions'], db['layout_pin_alignment']['actions'])
        twice, data = refine((a, *case[1:]))
        self.assertIs(twice, a)
        self.assertEqual(data['layout_pin_alignment']['stop_reason'], 'already_aligned')

    def test_renaming_reordering_translation_and_mirror_preserve_gain(self):
        for mirror in (False, True):
            original = stack()
            pl, comps, nets, index = original
            if mirror:
                pl.orient = [1-o for o in pl.orient]
            first, d1 = refine(original)
            rename = {'top': 'Z', 'load': 'Y', 'input': 'X'}
            cs = [dict(c, id=rename[c['id']], nodes={p:'n_'+n for p,n in c['nodes'].items()})
                  for c in reversed(comps)]
            ns = {'n_'+n: [(rename[name], pin) for name,pin in ts] for n,ts in reversed(list(nets.items()))}
            ix = {c['id']:i for i,c in enumerate(cs)}
            changed = deepcopy(pl)
            changed.comps = cs
            changed.cell_of = list(reversed(pl.cell_of)); changed.orient = list(reversed(pl.orient))
            changed.row_of = [r for r,c in changed.cell_of]
            changed.blocks = [[i] for i in range(len(cs))]
            changed.block_of = {i:i for i in range(len(cs))}
            changed.comp_at = {cell:i for i,cell in enumerate(changed.cell_of)}
            changed.column_x = [x+200 for x in pl.column_x]
            changed.row_y = [y+100 for y in pl.row_y]
            # Preserve the supply role while renaming non-power nodes only.
            cs[2]['nodes']['E'] = 'vdd'
            ns['vdd'] = ns.pop('n_vdd')
            cs[0]['nodes']['S'] = '0'
            ns['0'] = ns.pop('n_0')
            second, d2 = refine((changed, cs, ns, ix))
            self.assertEqual(d1['layout_pin_alignment']['current']['horizontal_error'], 0)
            self.assertEqual(d2['layout_pin_alignment']['current']['horizontal_error'], 0)
            for name,i in index.items():
                a = first.pos_of(i); b = second.pos_of(ix[rename[name]])
                self.assertEqual((a[0]+200, a[1]+100), b)

    def test_guest_frame_keeps_core_dx_and_real_host_pins(self):
        case = complementary()
        pl, _ = refine(case)
        comps = deepcopy(case[1])+[dict(id='guest', symbol='resistor', nodes={'1':'join','2':'0'})]
        index = {c['id']:i for i,c in enumerate(comps)}
        packed = make_frame(PAR, pl, comps, index, RoutingOptions())
        for name,old in case[3].items():
            for pin in pl.comps[old]['nodes']:
                self.assertEqual(packed.pin_world(index[name],pin), pl.pin_world(old,pin))

    def test_existing_modules_and_custom_power_connections_are_immutable(self):
        for attribute, value, reason in (
                ('passive_module_guides', {'module': {'routes': {}}}, 'inserted_modules_locked'),
                ('power_connections', [], 'custom_power_connections')):
            case = complementary()
            setattr(case[0], attribute, value)
            pl, data = refine(case)
            self.assertIs(pl, case[0])
            self.assertEqual(data['layout_pin_alignment']['stop_reason'], reason)

    def test_no_annealing_or_router_is_called(self):
        with patch('netlist2schematic.layout.structured_placement._anneal', side_effect=AssertionError), \
             patch('netlist2schematic.routing.sa_routing.final_route', side_effect=AssertionError):
            pl, data = refine(complementary())
        self.assertTrue(data['layout_pin_alignment']['applied'])

    def test_custom_grid_offsets_remain_grid_quantized(self):
        pl, data = refine(complementary(), options=RoutingOptions(grid_step=5))
        self.assertEqual(data['layout_pin_alignment']['current']['horizontal_error'], 0)
        self.assertTrue(all(abs(x/5-round(x/5)) < 1e-8 for x in pl.offset_x))

    def test_saved_coordinate_roundtrip_does_not_realign_or_drop_dx(self):
        from netlist2schematic.common.sa_saved import load_placement
        from netlist2schematic.flow.run_flow import _saved_positions
        case = complementary()
        pl, _ = refine(case)
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder)/'circuit.cir'
            source.write_text('.model P pmos\n.model N nmos\n'
                              'load join bias vdd vdd P\ninput join in 0 0 N\n', encoding='utf-8')
            # Netlist syntax needs MOS instance prefixes, unlike internal IDs.
            rename = {'load': 'Mload', 'input': 'Minput'}
            source.write_text(source.read_text(encoding='utf-8').replace('\nload ', '\nMload ')
                              .replace('\ninput ', '\nMinput '), encoding='utf-8')
            copied = deepcopy(pl)
            copied.comps = [dict(c, id=rename[c['id']]) for c in copied.comps]
            data = dict(source_netlist=str(source), placement=_saved_positions(copied, copied.comps),
                        layout_grid=dict(column_x=pl.column_x, row_y=pl.row_y))
            path = Path(folder)/'placement.json'
            path.write_text(json.dumps(data), encoding='utf-8')
            with patch.object(pins, 'refine_column_pins', side_effect=AssertionError('no saved-layout movement')):
                _, _, _, restored, comps, _, index = load_placement(path)
            for i,c in enumerate(copied.comps):
                for pin in c['nodes']:
                    self.assertEqual(copied.pin_world(i,pin), restored.pin_world(index[c['id']],pin))

    def test_skeleton_uses_electrical_nets_not_estimator_edges_and_runs_before_pack(self):
        from netlist2schematic.layout import structured_placement as sp
        from netlist2schematic.plugins.passive_skeleton import candidates
        events = []
        real_refine, real_pack = pins.refine_column_pins, candidates.pack
        def align(par, pl, cs, ns, ix, metadata, *args, **kw):
            self.assertFalse(any(net.startswith('__layout_attachment_edge_') for net in ns))
            for net, terminals in ns.items():
                for name, pin in terminals:
                    self.assertEqual(cs[ix[name]]['nodes'][pin], net)
            events.append('align')
            return real_refine(par, pl, cs, ns, ix, metadata, *args, **kw)
        def pack(*args, **kw):
            self.assertTrue(events and events[-1] == 'align')
            events.append('pack')
            return real_pack(*args, **kw)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'generic.cir'
            path.write_text('.model N nmos\n.model P pmos\n'
                'MP j b vdd vdd P\nMN j i 0 0 N\nRlink b j 1k\n', encoding='utf-8')
            with patch.object(pins, 'refine_column_pins', side_effect=align), \
                 patch.object(candidates, 'pack', side_effect=pack):
                results = list(sp.create_candidates(path, iterations=0, passive_skeleton='auto', skeleton_columns=True))
        self.assertEqual(events, ['align','pack','align','pack'])
        for result in results[1:]:
            self.assertIn('layout_pin_alignment', result[4])
            self.assertLessEqual(result[4]['passive_skeleton']['shared_local_budget']['completed_trials'], 128)


if __name__ == '__main__':
    main()
