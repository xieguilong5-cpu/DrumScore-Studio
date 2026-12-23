import json, sys, tempfile, threading, unittest, urllib.error, urllib.request
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import server

ROOT=Path(__file__).resolve().parents[1]

class AudioFeatureRemoved(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp=tempfile.TemporaryDirectory();cls.original=server.JOBS;server.JOBS=Path(cls.tmp.name)
        cls.http=server.ThreadingHTTPServer(('127.0.0.1',0),server.Handler);threading.Thread(target=cls.http.serve_forever,daemon=True).start()
        cls.base=f'http://127.0.0.1:{cls.http.server_port}'
        cls.audio,path=server.new_job('旧音频任务');state=server.get_state(cls.audio);state.update(kind='audio',status='audio_ready');server.put_state(path,state)
        cls.video,_=server.new_job('视频任务')
    @classmethod
    def tearDownClass(cls):cls.http.shutdown();cls.http.server_close();server.JOBS=cls.original;cls.tmp.cleanup()
    def status(self,path,data=None):
        headers={'X-App-Token':server.TOKEN,'Content-Type':'application/json'} if data is not None else {}
        req=urllib.request.Request(self.base+path,data=json.dumps(data).encode() if data is not None else None,headers=headers)
        try:
            with urllib.request.urlopen(req,timeout=10) as r:return r.status,r.read()
        except urllib.error.HTTPError as e:return e.code,e.read()
    def test_page_has_no_music_import(self):
        code,body=self.status('/');text=body.decode()
        self.assertEqual(code,200)
        for marker in ['音乐转鼓谱','audioImportBox','audioView','audio.js','audioResume']:self.assertNotIn(marker,text)
        self.assertEqual(self.status('/audio.js')[0],404)
    def test_audio_endpoints_are_gone(self):
        self.assertEqual(self.status('/api/audio-capabilities')[0],404)
        self.assertEqual(self.status('/api/audio-upload',{})[0],404)
    def test_old_audio_jobs_are_hidden_and_locked(self):
        code,body=self.status('/api/jobs');ids=[j['id'] for j in json.loads(body)]
        self.assertIn(self.video,ids);self.assertNotIn(self.audio,ids)
        self.assertEqual(self.status('/api/jobs/'+self.audio)[0],410)
        self.assertEqual(self.status(f'/api/jobs/{self.audio}/audio-resume',{'revision':1})[0],410)
    def test_no_audio_modules_remain(self):
        self.assertFalse(list(ROOT.glob('audio_*.py')))
        for name in ['server.py','engine.py','launch.py']:
            self.assertNotIn('import audio',(ROOT/name).read_text())

if __name__=='__main__':unittest.main()
