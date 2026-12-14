"""Keep both shipping manifests deployable and synced with the source tree."""
import json
import unittest
from scripts.configuration import ROOT, IMAGE, configuration, compose_text


class BundleTests(unittest.TestCase):
    def test_bundles_match_source(self):
        self.assertEqual(json.loads((ROOT / 'configuration.json').read_text()), configuration())
        self.assertEqual((ROOT / 'compose.yaml').read_text(), compose_text())
        for role, service in configuration(True)['services'].items():
            self.assertEqual(service['image'], IMAGE)
            self.assertEqual(service['command'], configuration()['spec']['services'][role]['args'])

    def test_ipc_and_boundaries(self):
        spec = configuration()['spec']
        self.assertTrue(spec['options']['isolateDevices'])
        self.assertEqual(set(spec['services']), {'camera', 'detector', 'motion', 'console'})
        self.assertEqual(spec['edgewire']['services'],
                         [{'name':'cell','protocol':'tcp','service':'console','port':8080}])
        for name, service in spec['services'].items():
            self.assertNotIn('ports', service)
            self.assertNotIn('mounts', service)
            self.assertEqual(service['user'], '10001:10001')
            self.assertEqual(service['args'][-1], name)
            if name == 'camera':
                self.assertEqual(service['ipc'], 'shareable')
                self.assertEqual(service['shmSize'], '64Mi')
            else:
                self.assertEqual(service['ipc'], 'service:camera')
                self.assertEqual(service['dependsOn']['camera']['condition'], 'service_started')
                self.assertNotIn('shmSize', service)

    def test_assets(self):
        from console import assets
        files = assets()
        for name in ['index.html', 'app.js', 'style.css', 'arm-gl.js', 'Archivo.woff2', 'admiral-logo-ink.svg']:
            self.assertTrue(files[name])

    def test_local_port_is_opt_in(self):
        local = (ROOT / 'compose.local.yaml').read_text()
        self.assertIn('127.0.0.1:18080:8080', local)
        self.assertNotIn('ports:', compose_text())
        self.assertNotIn('BIND', compose_text())
        self.assertEqual({s['image'] for s in configuration(True)['services'].values()}, {IMAGE})
