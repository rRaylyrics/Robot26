import unittest
from physical_event_contract import PhysicalEvent, confirmed_pickup, confirmed_supported, validate_event, matching_event_facts, source_bound_event, dedupe_source_events


class EventFactsTest(unittest.TestCase):
    def args(self):
        return dict(event_id="f1",object_type="cup",task_id="task-one",goal_id="place_cup",
                    observed_at=2.0,before_frame_id="i1",after_frame_id="i2",source_camera="right wrist")

    def test_merely_clamping_not_secure_grasp(self):
        actual=confirmed_pickup(**self.args(),moves_with_gripper=True,clear_of_support=False)
        self.assertIsNone(actual)

    def test_pickup_confirmed_with_support_detachment(self):
        item=confirmed_pickup(**self.args(),moves_with_gripper=True,clear_of_support=True)
        self.assertEqual(item.type,"confirmed_grasp")
        self.assertEqual(validate_event(item,5.0)["goal_id"],"place_cup")

    def test_only_actual_supported_rest_allows_confirmed_place(self):
        self.assertIsNone(confirmed_supported(**self.args(),opened_since_contact=True,
                                                rests_on_support=False))
        actual=confirmed_supported(**self.args(),opened_since_contact=True,rests_on_support=True)
        self.assertEqual(actual.type,"released_supported")

    def test_cannot_use_different_goal_epoch_as_wrong_justification(self):
        actual=confirmed_pickup(**self.args(),moves_with_gripper=True,clear_of_support=True)
        with self.assertRaises(ValueError):
            validate_event(actual,actual.observed_at)
        section=matching_event_facts([actual],task_id="task-one",goal_id="place_cup",correction_epoch=0,current_time=5)
        self.assertEqual(len(section),1)
        self.assertEqual(matching_event_facts([actual],task_id="other",goal_id="place_cup",correction_epoch=0,current_time=5),())


class SourceTimeBindingTest(unittest.TestCase):
    def frames(self):
        return [{'frame_id':'before','at':8.8,'camera':'front'},
                {'frame_id':'after','at':90.97,'camera':'front'}]

    def event(self,**patch):
        data=dict(type='place',object='orange cup',destination='yellow saucer',
                  before_frame_id='before',frame_id='after',evidence='direct',time=999999)
        data.update(patch);return data

    def test_model_text_does_not_reassign_the_recorded_cohort_time(self):
        item=source_bound_event(self.event(),self.frames(),cutoff=92.21,
                                 task_id='m',goal_id='m',correction_epoch=0)
        self.assertEqual(item['time'],90.97)
        self.assertEqual(dedupe_source_events([item,item]),[item])

    def test_invalid_reverse_history_never_counts(self):
        with self.assertRaises(ValueError):
            source_bound_event(self.event(before_frame_id='after',frame_id='before'),self.frames(),
                cutoff=92.21,task_id='m',goal_id='m')

    def test_future_frame_id_can_not_be_borrowed_from_further_step(self):
        frames=self.frames()+[{'frame_id':'future','at':99.0,'camera':'front'}]
        with self.assertRaises(ValueError):
            source_bound_event(self.event(frame_id='future'),frames,cutoff=92.21,
                task_id='m',goal_id='m')

    def test_empty_support_or_task_result_is_not_admissible(self):
        with self.assertRaises(ValueError):
            source_bound_event(self.event(destination=''),self.frames(),cutoff=100,
                task_id='m',goal_id='m')
        with self.assertRaises(ValueError):
            source_bound_event(self.event(type='complete'),self.frames(),cutoff=100,
                task_id='m',goal_id='m')

    def test_identity_contact_only_does_not_enlarge_its_goal_scope(self):
        result=source_bound_event(self.event(type='carry',destination=''),self.frames(),
            cutoff=100,task_id='m',goal_id='cup on saucer')
        self.assertEqual(result['goal_id'],'cup on saucer')

    def test_scope_and_clock_are_not_taken_from_unverified_prose(self):
        with self.assertRaises(ValueError):
            source_bound_event(self.event(),self.frames(),cutoff=float('nan'),
                               task_id='m',goal_id='m')
        with self.assertRaises(ValueError):
            source_bound_event(self.event(),self.frames(),cutoff=100,
                               task_id='',goal_id='m')
        with self.assertRaises(ValueError):
            source_bound_event(self.event(),self.frames(),cutoff=100,
                               task_id='m',goal_id='m',correction_epoch=True)


if __name__ == "__main__":
    unittest.main()
