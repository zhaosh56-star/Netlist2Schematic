"""Complete module orientation choices never relax electrical geometry."""
from copy import deepcopy
from itertools import islice
from time import perf_counter
import unittest
from unittest.mock import patch

from tests.test_terminal_slots import incumbent,fixture,OPTIONS
from tests.test_passive_placement import mos,resistor
from tests.test_series_alignment import PAR
from netlist2schematic.plugins.passive_skeleton.module_alternatives import alternatives,frame_preserved
from netlist2schematic.plugins.passive_skeleton.terminal_slots import _channels
from netlist2schematic.plugins.passive_skeleton.normal_choice import _pose_stream
from netlist2schematic.plugins.passive_skeleton.module_connections import check_guides
from netlist2schematic.plugins.preflight.placement_preflight import _static_faults
from netlist2schematic.routing.routing_rules import build_scene
from netlist2schematic.routing.orthogonal_router import RoutingFailure


def generate(args,group=None,deadline=None):
    frame,comps,nets,index,plan=args
    group=group or plan['groups'][0]
    scene=build_scene(PAR,nets,frame,index,options=OPTIONS)
    return alternatives(PAR,frame,comps,nets,index,group,OPTIONS,scene,
        _channels(scene,frame.layout_guest_ids),deadline or perf_counter()+5)


class ModuleAlternativeTests(unittest.TestCase):
    def test_whole_series_parallel_and_source_poses_preserve_all_other_devices(self):
        for kind,topology in (('R','single'),('C','single'),('L','single'),('D','single'),
                              ('V','single'),('I','single'),('V','series'),('R','parallel')):
            with self.subTest(kind=kind,topology=topology):
                devices,cells,_=fixture(kind,topology);args=incumbent(devices,cells)
                before=deepcopy(args[0].__dict__);own=args[0].layout_guest_ids
                with patch('netlist2schematic.routing.orthogonal_router._find_path',side_effect=AssertionError('No A*')):
                    choices=list(islice(generate(args),16))
                self.assertTrue(choices)
                self.assertEqual(args[0].passive_local_offsets,before['passive_local_offsets'])
                self.assertTrue(all(frame_preserved(args[0],p,own) for p in choices))
                self.assertTrue(all(p.comps==args[0].comps for p in choices))
                self.assertTrue(any(p.orient!=args[0].orient for p in choices))

    def test_bridge_candidates_include_inner_channels_and_use_both_real_ends(self):
        devices=dict(A=mos('left','ga'),B=mos('right','gb'),R=resistor('left','middle'),C=resistor('middle','right','C'))
        args=incumbent(devices,dict(A=(1,1),B=(1,5)))
        choices=list(islice(generate(args),48))
        self.assertTrue(choices)
        legal=[]
        for p in choices:
            faults=_static_faults(PAR,p,args[2],args[3],OPTIONS,perf_counter()+2)
            if not faults['count'] and not faults['hard'] and not check_guides(PAR,p,args[2],args[3],OPTIONS):legal.append(p)
        self.assertTrue(legal)
        for p in legal:
            self.assertTrue(frame_preserved(args[0],p,args[0].layout_guest_ids))
            self.assertEqual(set(p.passive_module_guides[args[4]['groups'][0]['id']]['routes']),{'left','middle','right'})

    def test_inline_and_centred_tail_roles_are_not_rotated(self):
        devices=dict(A=mos('top','a','mid'),B=mos('bottom','b'),R=resistor('mid','bottom'))
        args=incumbent(devices,dict(A=(0,2),B=(2,2)))
        self.assertEqual(list(generate(args)),[])
        devices,cells,_=fixture();args=incumbent(devices,cells)
        group=deepcopy(args[4]['groups'][0]);group['source_node_anchor']=dict(net='input',terminals=[['MHOST','G']])
        self.assertEqual(list(generate(args,group)),[])

    def test_quota_stream_interleaves_and_preserves_old_translation_options(self):
        self.assertEqual(list(_pose_stream(iter([1,2,3]),iter(['a','b']))),['a',1,'b',2,3])

    def test_timeout_prevents_even_the_first_unfinished_pose(self):
        devices,cells,_=fixture();args=incumbent(devices,cells)
        with self.assertRaises(RoutingFailure):list(generate(args,deadline=perf_counter()-1))

    def test_mutating_an_unrelated_active_port_is_rejected(self):
        devices,cells,_=fixture();args=incumbent(devices,cells)
        trial=deepcopy(args[0]);trial.orient[args[3]['MHOST']]^=1
        self.assertFalse(frame_preserved(args[0],trial,args[0].layout_guest_ids))


if __name__=='__main__':unittest.main()
