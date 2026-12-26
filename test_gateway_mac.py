import json, tempfile, unittest, sys
from pathlib import Path
from unittest.mock import patch, Mock
from urllib.request import Request
from urllib.error import HTTPError, URLError
import runrunit_api as api

@unittest.skipUnless(sys.platform=='darwin','Mac gateway')
class Gateway(unittest.TestCase):
    def setUp(self):
        import rr_budget
        self.root=Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(rr_budget,'ROOT',self.root))
        self.server=self.root/rr_budget.SERVER
        self.server.write_text('{"host":"exemplo","counter":"/bin/contador","gateway":"/bin/gateway"}')
        self.enterContext(patch.object(api,'USE_GATEWAY',True))
        self.ssh=self.enterContext(patch('rr_budget.subprocess.check_output'))
        self.direct=self.enterContext(patch('rr_budget.budget',side_effect=AssertionError))
    def test_forward_once(self):
        self.ssh.return_value=b'{"status":200,"headers":{"Content-Type":"application/json"},"body":{"ok":true}}'
        self.assertTrue(api.call('PUT','/tasks/42',{'task':{'title':'exemplo'}})['body']['ok'])
        self.ssh.assert_called_once()
        self.assertEqual(self.ssh.call_args.args[0][-2:],['exemplo','/bin/gateway'])
        self.assertEqual(json.loads(self.ssh.call_args.kwargs['input']),dict(source='cli',method='PUT',path='/tasks/42',data={'task':{'title':'exemplo'}},if_none_match=None))
    def test_offline(self):
        self.ssh.side_effect=OSError
        with self.assertRaises(SystemExit): api.call('POST','/comments',{})
        self.ssh.assert_called_once()
    def test_incomplete_server_sends_nothing(self):
        import rr_budget
        for text in ('{}','x','{"host":"-oProxyCommand=x","counter":"/bin/c","gateway":"/bin/g"}',None):
            if text is None: self.server.unlink()
            else: self.server.write_text(text)
            with self.assertRaises(SystemExit): api.call('POST','/comments',{})
            with self.assertRaises(rr_budget.CounterOffline): rr_budget.central({})
        self.ssh.assert_not_called()
    def test_destination(self):
        with self.assertRaises(URLError):
            api.open_api(Mock(),Request('https://example.org/',headers={'App-Key':'dummy'}),30)
        self.ssh.assert_not_called()
    def test_throttle(self):
        self.ssh.return_value=b'{"status":429,"headers":{"Retry-After":"12"},"body":null}'
        with self.assertRaises(HTTPError) as cm:
            api.urlopen(Request(api.BASE_URL+'/tasks'))
        self.assertEqual(cm.exception.headers['Retry-After'],'12')
        cm.exception.close()
        self.ssh.assert_called_once()
    def test_download(self):
        import rr_upload
        self.ssh.return_value=b'{"status":200,"headers":{},"body":{"sha256":"digest"}}'
        self.assertEqual(rr_upload.download_hash(42),'digest')
