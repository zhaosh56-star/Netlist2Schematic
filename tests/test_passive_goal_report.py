"""Report failures must not confuse a valid drawing with a routing failure."""
from copy import deepcopy
import unittest

from tools.evaluate_passive_goal import summarize


class PassiveGoalReportTests(unittest.TestCase):
    def row(self,choice=None):
        return dict(tag='example',status='valid',routing_stage='normal',selected_candidate='2',
            baseline=dict(metrics=dict(wirelength=100,crossings=0,bends=2)),
            metrics=dict(wirelength=90,crossings=0,bends=1),module_choice=choice,
            attempts=[dict(elapsed_seconds=2.)])

    def test_valid_drawing_without_a_module_report_is_counted(self):
        result=summarize(dict(cases=[self.row()]))
        self.assertEqual(result['valid'],1);self.assertEqual(result['applied'],[])
        self.assertEqual(result['metric_changes'],dict(improved=1))

    def test_failed_and_degraded_results_are_not_counted_as_complete_success(self):
        one=self.row(dict(applied=True));two=deepcopy(one);three=deepcopy(one)
        two.update(tag='failed',status='failed');three.update(tag='bus',status='degraded',routing_stage='bus_fallback')
        result=summarize(dict(cases=[one,two,three]))
        self.assertEqual(result['valid'],1);self.assertEqual(result['failed'],['failed'])
        self.assertEqual(result['applied'],['example'])
        self.assertEqual(result['totals']['current']['wirelength'],90)


if __name__=='__main__':unittest.main()
