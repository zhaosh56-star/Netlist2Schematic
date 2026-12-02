"""Coordinated passive arms preserve every real active port and safety rule."""
from copy import deepcopy
from time import perf_counter
import unittest
from unittest.mock import patch

from tests.test_terminal_slots import incumbent, OPTIONS
from tests.test_passive_placement import mos, resistor
from tests.test_series_alignment import PAR
from netlist2schematic.plugins.passive_skeleton import junction_modules as joint
from netlist2schematic.plugins.passive_skeleton import normal_choice
from netlist2schematic.routing.sa_routing import final_route
from netlist2schematic.routing.orthogonal_router import RoutingFailure


def fixture(kind='NMOS', renamed=False, mirrored=False, shift=(0,0)):
    parts = dict(LEFT=mos('left','control','tail'), RIGHT=mos('right','control','tail'),
                 A=resistor('left','control'), B=resistor('right','control'))
    cells = dict(LEFT=(1,1), RIGHT=(1,4))
    orientations = dict(LEFT=1, RIGHT=0)
    if kind in ('NPN','PNP'):
        for name in cells:
            part=parts[name]
            parts[name]=dict(cls='BJT',type=kind,c=part['d'],b=part['g'],e=part['s'],model=kind)
    elif kind=='PMOS':
        for name in cells:
            parts[name].update(type=kind,bulk='vdd',s='vdd',model=kind)
    if mirrored:
        cells=dict(LEFT=(1,4),RIGHT=(1,1));orientations=dict(LEFT=0,RIGHT=1)
    names={n:n+'changed' if renamed else n for n in parts}
    if renamed:
        fields={'d','g','s','bulk','c','b','e','a'}
        net=lambda n:n if n in ('0','vdd') else 'changed_'+n
        parts={names[n]:{k:net(v) if k in fields else v for k,v in part.items()}
               for n,part in reversed(list(parts.items()))}
        cells={names[n]:v for n,v in cells.items()}
        orientations={names[n]:v for n,v in orientations.items()}
    args=incumbent(parts,cells,orientations)
    pl=args[0]
    if any(shift):
        pl.column_x=[x+shift[0] for x in pl.column_x];pl.row_y=[y+shift[1] for y in pl.row_y]
        move=lambda p:tuple(p[k]+shift[k] for k in (0,1))
        for guide in pl.passive_module_guides.values():
            guide['ports']=[move(p) for p in guide['ports']]
            for key in ('routes','internal_routes'):
                guide[key]={n:[(move(a),move(b)) for a,b in ss] for n,ss in guide[key].items()}
    return args,names


def run(args,**kwargs):
    return joint.refine_junctions(PAR,*args,OPTIONS,
        deadline=kwargs.pop('deadline',perf_counter()+2),max_trials=kwargs.pop('max_trials',16),**kwargs)


class JunctionModuleTests(unittest.TestCase):
    def assert_frame(self,args,after):
        before,comps,nets,index,plan=args
        self.assertEqual(before.cell_of,after.cell_of)
        self.assertEqual(before.column_x,after.column_x);self.assertEqual(before.row_y,after.row_y)
        for i in range(len(comps)):
            if i not in before.layout_guest_ids:
                self.assertEqual(before.pos_of(i),after.pos_of(i));self.assertEqual(before.orient[i],after.orient[i])
        self.assertEqual(before.comps,after.comps)

    def test_real_ports_define_two_arms_and_form_a_valid_t(self):
        args,_=fixture();snapshot=deepcopy(args[0].__dict__)
        with patch('netlist2schematic.routing.orthogonal_router._find_path',side_effect=AssertionError('No A* in placement')):
            after,report=run(args)
        self.assertTrue(report['applied'],report)
        self.assertEqual(report['actions'][0]['after_error'],0)
        self.assertLess(report['actions'][0]['after']['estimated_cost'],report['actions'][0]['before']['estimated_cost'])
        self.assertEqual(args[0].passive_local_offsets,snapshot['passive_local_offsets'])
        self.assert_frame(args,after)
        self.assertTrue(final_route(PAR,args[2],after,args[3])[2]['valid'])

    def test_renaming_order_translation_and_reflection_keep_the_relation(self):
        args,names=fixture();first,report=run(args)
        for kw in (dict(renamed=True),dict(shift=(200,400)),dict(mirrored=True)):
            other,othernames=fixture(**kw);second,result=run(other)
            self.assertTrue(result['applied'],(kw,result));self.assertEqual(result['actions'][0]['after_error'],0)
            self.assert_frame(other,second)
            self.assertTrue(final_route(PAR,other[2],second,other[3])[2]['valid'])
            if not kw.get('mirrored'):
                delta=kw.get('shift',(0,0))
                for n in names:
                    self.assertEqual(second.pos_of(other[3][othernames[n]]),tuple(first.pos_of(args[3][n])[k]+delta[k] for k in (0,1)))

    def test_mos_polarity_and_bjt_use_port_roles(self):
        for kind in ('PMOS','NPN','PNP'):
            with self.subTest(kind=kind):
                args,_=fixture(kind);after,report=run(args)
                self.assertEqual(len(report['relations']),1)
                self.assert_frame(args,after)
                self.assertTrue(final_route(PAR,args[2],after,args[3])[2]['valid'])

    def test_common_bias_alone_is_not_enough(self):
        args,_=fixture();plan=deepcopy(args[4]);comps=args[1]
        # The remote end belongs to neither of the shared-control hosts.
        plan['groups'][0]['anchors']['left']=[['RIGHT','S']]
        # Both arms now belong to RIGHT, so no unique two-sided assignment.
        relations,skipped=joint.discover(plan,comps)
        self.assertFalse(relations);self.assertTrue(skipped)

    def test_three_control_hosts_are_ambiguous_not_arbitrary_pairs(self):
        args,_=fixture();plan=deepcopy(args[4])
        for g in plan['groups']:g['anchors']['control'].append(['THIRD','G'])
        comps=args[1]+[dict(id='THIRD',symbol='nmos')]
        self.assertFalse(joint.discover(plan,comps)[0])

    def test_shared_arm_does_not_merge_relations(self):
        args,_=fixture();plan=deepcopy(args[4])
        plan['groups'].append(deepcopy(plan['groups'][0]))
        self.assertFalse(joint.discover(plan,args[1])[0])

    def test_fixed_or_existing_paired_family_is_preserved(self):
        for family in (False,True):
            args,_=fixture()
            if family:args[4]['families']=[dict(groups=[args[4]['groups'][0]['id']])]
            else:args[0].fixed={args[3]['A']}
            after,report=run(args)
            self.assertIs(after,args[0]);self.assertFalse(report['applied'])
            self.assertEqual(report['skipped'][0]['reason'],'fixed_or_coupled_module')

    def test_static_failure_and_expired_budget_keep_the_complete_incumbent(self):
        args,_=fixture()
        with patch('netlist2schematic.plugins.preflight.placement_preflight._static_faults',
                   return_value=dict(count=1,hard={'body_overlap'},violations=[])):
            after,report=run(args)
        self.assertIs(after,args[0]);self.assertFalse(report['applied'])
        for kw in (dict(max_trials=0),dict(deadline=0)):
            after,report=run(args,**kw)
            self.assertIs(after,args[0]);self.assertFalse(report['applied']);self.assertEqual(report['trials'],0)

    def test_unfinished_score_is_never_committed(self):
        args,_=fixture();actual=joint._joint_score;calls=0
        def score(*a,**kw):
            nonlocal calls
            calls+=1
            if calls>1:raise RoutingFailure('deadline',dict(reason='quality_time_budget'))
            return actual(*a,**kw)
        with patch.object(joint,'_joint_score',side_effect=score):after,report=run(args)
        self.assertIs(after,args[0]);self.assertEqual(report['stop_reason'],'time_budget')

    def test_later_timeout_keeps_the_already_checked_joint_choice(self):
        args,_=fixture();best,report=run(args)
        def proposals(*a,**kw):
            yield best
            raise RoutingFailure('deadline',dict(reason='quality_time_budget'))
        with patch.object(joint,'proposals',side_effect=proposals):after,result=run(args)
        self.assertTrue(result['applied']);self.assertIs(after,best)
        self.assertEqual(result['stop_reason'],'time_budget')

    def test_joint_and_individual_choices_share_quota_and_preserve_committed_arms(self):
        args,_=fixture()
        for limit in (0,1,16,64):
            after,report=normal_choice.refine_modules(PAR,*args,OPTIONS,seconds=2,max_trials=limit)
            self.assertLessEqual(report['trials'],limit)
            self.assert_frame(args,after)
            if report.get('joint_nodes',{}).get('applied'):
                self.assertTrue(all(x['reason']=='joint_node_preserved' for x in report['skipped']))
                self.assertEqual(report['modules'],[])


if __name__=='__main__':unittest.main()
