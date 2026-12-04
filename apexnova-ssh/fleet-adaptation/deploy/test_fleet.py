import importlib.util
import json
from pathlib import Path
import unittest
import xml.etree.ElementTree as ET

spec = importlib.util.spec_from_file_location('fleet', Path(__file__).with_name('fleet.py'))
fleet = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fleet)


class FleetTests(unittest.TestCase):
    def setUp(self):
        self.config = json.loads(Path(__file__).with_name('fleet.json').read_text())

    def test_duplicate_ids_and_overlapping_spawns_are_rejected(self):
        self.config['vehicles'][1]['sysid'] = 1
        with self.assertRaisesRegex(ValueError, 'Duplicate sysid'):
            fleet.validate(self.config)
        self.setUp()
        self.config['vehicles'][1]['position_m'] = [0, 0]
        with self.assertRaisesRegex(ValueError, 'too close'):
            fleet.validate(self.config)

    def test_single_selection_and_port_isolation(self):
        all_vehicles = fleet.validate(self.config)
        self.assertEqual(len({v['fdm_port'] for v in all_vehicles}), 3)
        self.assertEqual(len({v['camera_topic'] for v in all_vehicles}), 3)
        self.config.update(mode='single', single_vehicle='small')
        self.assertEqual([v['name'] for v in fleet.validate(self.config)], ['small'])

    def test_generated_models_have_independent_camera_and_plugin(self):
        base = fleet.WS / 'config/lightweight-camera/models'
        for v in fleet.validate(self.config):
            uris = {n: f'fleet_{v["name"]}_{n}' for n in ['iris_with_gimbal', 'iris_with_standoffs', 'gimbal_small_3d']}
            root = ET.fromstring(fleet.model_xml(base/'iris_with_gimbal/model.sdf', v, self.config, uris))
            self.assertEqual(root.findtext('.//fdm_port_in'), str(v['fdm_port']))
            self.assertTrue(all(x.text.startswith(v['gimbal_prefix'] + '/') for x in root.findall('.//cmd_topic')))
            commands = {x.text for x in root.findall('.//cmd_topic')}
            controllers = {x.text for x in root.findall('.//plugin/topic')}
            self.assertFalse(commands & controllers)
            camera = ET.fromstring(fleet.model_xml(base/'gimbal_small_3d/model.sdf', v, self.config, uris))
            self.assertEqual(camera.findtext('.//sensor/topic'), v['camera_topic'])
            source = self.config['camera']['source']
            self.assertEqual(camera.findtext('.//camera/image/width'), str(source['width']))
            self.assertEqual(camera.findtext('.//camera/image/height'), str(source['height']))
            self.assertEqual(camera.findtext('.//sensor/update_rate'), str(source['fps']))
            self.assertEqual(camera.findtext('.//camera/visibility_mask'), str(0x3fffffff ^ (1 << (v['instance']+1))))
            self.assertEqual(camera.findtext('.//plugin[@name="gz::sim::systems::JointStatePublisher"]/topic'), v['gimbal_prefix'] + '/joint_state')

    def test_sensor_rate_cannot_underrun_controller(self):
        self.config['simulation']['control_hz'] = 400
        with self.assertRaisesRegex(ValueError, 'gyro checks'):
            fleet.validate(self.config)

    def test_small_rotor_feedback_scales_with_inertia(self):
        base = fleet.WS / 'config/lightweight-camera/models'
        for v in fleet.validate(self.config):
            with self.subTest(vehicle=v['name']):
                model = ET.fromstring(fleet.model_xml(base/'iris_with_gimbal/model.sdf', v, self.config, {}))
                body = ET.fromstring(fleet.model_xml(base/'iris_with_standoffs/model.sdf', v, self.config, {}))
                controls = model.findall('.//control[type="VELOCITY"]')
                self.assertEqual(len(controls), 4)
                expected_gain = .2 * min(1.0, (v['scale'] / 1.8) ** 2)
                for c in controls:
                    self.assertAlmostEqual(float(c.findtext('p_gain')), expected_gain)
                    rotor = c.findtext('jointName').split('::')[-1].removesuffix('_joint')
                    inertia = float(body.findtext(f'.//link[@name="{rotor}"]/inertial/inertia/izz'))
                    # Explicit velocity feedback must stay below its flip
                    # instability threshold at the configured physics step.
                    self.assertLess(expected_gain / (self.config['simulation']['physics_hz'] * inertia), 2)
                for c in model.findall('.//control[type="COMMAND"]'):
                    self.assertEqual(float(c.findtext('p_gain')), 2)


if __name__ == '__main__':
    unittest.main()
