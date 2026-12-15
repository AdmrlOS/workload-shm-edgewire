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

    def test_gpu_bundles_match_source(self):
        self.assertEqual(json.loads((ROOT / 'configuration.gpu.json').read_text()), configuration(gpu=True))
        self.assertEqual((ROOT / 'compose.gpu.yaml').read_text(), compose_text(gpu=True))

    def test_gpu_stage(self):
        base, spec = configuration()['spec'], configuration(gpu=True)['spec']
        services = spec['services']
        self.assertEqual(set(services), set(base['services']) | {'gpu-consumer', 'gpu-producer'})
        # The cell itself is unchanged apart from the owner's larger segment.
        for role, service in base['services'].items():
            self.assertEqual({k: v for k, v in services[role].items() if k != 'shmSize'},
                             {k: v for k, v in service.items() if k != 'shmSize'})
        self.assertEqual(services['camera']['shmSize'], '128Mi')
        self.assertFalse(spec['options']['isolateDevices'])
        self.assertEqual(spec['edgewire'], base['edgewire'])
        for name in ('gpu-consumer', 'gpu-producer'):
            service = services[name]
            self.assertEqual(service['ipc'], 'service:camera')
            self.assertEqual(service['user'], '10001:10001')
            self.assertEqual(service['args'][0], '/opt/cell/bin/gpushare')
            self.assertTrue(service['args'][2].startswith('/dev/shm/'))  # socket on the shared tmpfs
            self.assertNotIn('ports', service)
            self.assertEqual(service['groupAdd'], ['28'])
        self.assertEqual(services['gpu-producer']['dependsOn']['gpu-consumer']['condition'], 'service_started')

    def test_gpu_results_parse(self):
        import tempfile
        from console import gpu_results
        self.assertIsNone(gpu_results('/nonexistent/gpushare.jsonl'))
        with tempfile.NamedTemporaryFile('w', suffix='.jsonl') as f:
            f.write('{"role":"producer","test":"env","cuda":0}\n'
                    '{"role":"producer","test":"memfd","ok":true}\n'
                    '{"role":"producer","bench":"memfd_zero_copy_pool","frame":"4k_rgba","handoff_p50_us":20.5}\n'
                    '{"role":"producer","event":"done"}\n{"role":"produ')  # torn last line
            f.flush()
            g = gpu_results(f.name)
        self.assertTrue(g['done'])
        self.assertEqual(g['env']['cuda'], 0)
        self.assertEqual([t['test'] for t in g['tests']], ['memfd'])
        self.assertEqual(g['benches'][0]['handoff_p50_us'], 20.5)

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
