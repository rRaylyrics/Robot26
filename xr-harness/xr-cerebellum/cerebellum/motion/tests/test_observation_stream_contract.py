import unittest

import motion_pb2 as pb
import motion_pb2_grpc as pbg


class ObservationStreamContractTests(unittest.TestCase):
    def test_batch_and_source_sequence_fields_are_wire_compatible(self):
        image = pb.EncodedImage(
            data=b"jpeg", format="jpeg", frame_id="camera_front",
            timestamp_unix_ms=123, timestamp_source="header", source_sequence=9)
        observation = pb.RobotObservation(
            camera_front=image, batch_id="obs-9-10-11",
            capture_timestamp_unix_ms=123)
        round_trip = pb.RobotObservation.FromString(observation.SerializeToString())
        self.assertEqual(round_trip.batch_id, "obs-9-10-11")
        self.assertEqual(round_trip.camera_front.source_sequence, 9)

    def test_stream_methods_are_in_generated_stub(self):
        service = pb.DESCRIPTOR.services_by_name["CerebellumMotion"]
        names = {method.name for method in service.methods}
        self.assertIn("StreamObs", names)
        self.assertIn("StreamInput", names)


if __name__ == "__main__":
    unittest.main()
