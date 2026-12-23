import copy, io, json, sys, tempfile, threading, unittest, urllib.error, urllib.parse, urllib.request
from pathlib import Path
from unittest.mock import patch
from PIL import Image, ImageDraw
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import engine,server

class IntegrityTests(unittest.TestCase):
 def test_section_ending_with_half_width_staff_is_not_dropped(self):
  im=Image.new('RGB',(1280,720),'white');draw=ImageDraw.Draw(im)
  for top,right in [(120,1223),(300,653),(480,1223)]:
   for y in range(top,top+37,9):draw.line((37,y,right,y),fill='black')
   for x in [70,min(345,right),right]:draw.line((x,top,x,top+36),fill='black')
  staves=engine.detect_staves(im)
  self.assertEqual([s['y'] for s in staves],[120,300,480]);self.assertEqual(staves[1]['staff_right'],654)
 def test_time_signature_vertical_stroke_is_not_a_barline(self):
  im=Image.new('L',(620,153),255);draw=ImageDraw.Draw(im)
  for y in range(72,109,9):draw.line((15,y,605,y),fill=0)
  draw.line((62,72,62,108),fill=0)
  for y in [79,89,101]:draw.point((62,y),fill=255)
  for x in [300,600]:draw.line((x,72,x,108),fill=0)
  self.assertEqual(engine.barlines(im,72,9,55),[300,600])
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.job=Path(self.tmp.name);(self.job/'rows').mkdir();(self.job/'frames').mkdir();self.rows=[]
  for idx,(start,bars) in enumerate([(1,[150,300,450,600]),(5,[300,600])]):
   im=Image.new('L',(620,153),255);d=ImageDraw.Draw(im)
   for y in [72,81,90,99,108]:d.line((16,y,600,y),fill=0)
   d.line((29,74,29,105),fill=0,width=3);d.line((36,74,36,105),fill=0,width=3)
   for x in bars:d.line((x,72,x,108),fill=0)
   if idx==1:d.rectangle((bars[-1]-4,72,bars[-1],108),fill=0)  # final barline
   for x in [70,130,260,350,420,550]:d.ellipse((x,91,x+9,97),fill=0);d.line((x+9,94,x+9,55),fill=0)
   rid=f'r{idx:03d}';im.save(self.job/'rows'/f'{rid}.png')
   frame=Image.new('RGB',(640,300),'white');frame.paste(im,(0,28));frame.save(self.job/'frames'/f'{rid}.png')
   self.rows.append(dict(id=rid,start=start,bars=bars,reviewed=True,issues=[],space=9,anchor=72,height=153,left=0,right=620,prefix=55,y=100,top=-62,bottom=68,frame=rid+'.png',time=idx*10,alternatives=[]))
  self.state=dict(title='验证谱面',rows=self.rows,source_url='',id='test-job',status='review',revision=1)
 def tearDown(self):self.tmp.cleanup()
 def test_export_carries_all_measures_and_images(self):
  name,audit=engine.export_pdf(self.job,self.state,dict(title='验证谱面',margin=10,density='compact',endpoints_confirmed=True))
  self.assertEqual(audit['measures'],6);self.assertEqual(audit['last_system'],[5,6]);self.assertEqual(audit['embedded_images_verified'],2)
  pdf=engine.PdfReader(str(self.job/name));self.assertEqual(len(pdf.pages),1);self.assertAlmostEqual(float(pdf.pages[0].mediabox.width),595.2756,places=2)
  self.assertEqual([x['number'] for x in audit['provenance']],list(range(1,7)))
 def test_a_gap_after_a_repeat_sign_cannot_export(self):
  im=Image.open(self.job/'rows/r000.png');d=ImageDraw.Draw(im)
  for y in (84,93):d.ellipse((588,y,592,y+4),fill=0)  # :| before the last barline of row 1
  im.save(self.job/'rows/r000.png');self.rows[1]['start']=9  # bars 1-4 twice: the next row is 9
  with self.assertRaisesRegex(engine.ScoreError,'连续性'):engine.export_pdf(self.job,self.state,{'title':'验证谱面'})
 def test_export_needs_no_manual_review(self):
  for r in self.rows:r['reviewed']=False
  name,audit=engine.export_pdf(self.job,self.state,{'title':'验证谱面'})
  self.assertEqual(audit['measures'],6);self.assertTrue(engine.read_json(self.job/'verification.json')['passed'])
 def test_an_unchecked_export_is_numbered_in_order(self):
  self.rows[1]['start']=9  # a gap: refused normally, exported on request with numbers in order
  name,audit=engine.export_pdf(self.job,self.state,{'title':'验证谱面','unchecked':True})
  self.assertEqual([x['number'] for x in audit['provenance']],[1,2,3,4,5,6])
 def test_missing_measure_cannot_export(self):
  self.rows[0]['bars'].pop()
  with self.assertRaisesRegex(engine.ScoreError,'连续性'):engine.export_pdf(self.job,self.state,{'endpoints_confirmed':True})
 def test_missing_final_barline_blocks_export(self):
  im=engine.Image.open(self.job/'rows/r001.png');engine.ImageDraw.Draw(im).rectangle((595,72,599,108),fill=255);engine.ImageDraw.Draw(im).line((600,72,600,108),fill=0);im.save(self.job/'rows/r001.png')
  with self.assertRaisesRegex(engine.ScoreError,'终止线'):engine.export_pdf(self.job,self.state,{})
  self.assertFalse(list(self.job.glob('*.pdf')))
 def test_invalid_crop_leaves_image_intact(self):
  p=self.job/'rows/r000.png';before=p.read_bytes()
  with self.assertRaises(engine.ScoreError):engine.update_row(self.job,copy.deepcopy(self.rows[0]),{'bottom':8})
  self.assertEqual(before,p.read_bytes())
 def test_outside_url_is_rejected_without_network(self):
  with patch.object(engine,'curl') as curl:
   with self.assertRaises(engine.ScoreError):engine.download_bilibili('https://127.0.0.1/private',self.job,lambda *a:None)
   curl.assert_not_called()

class HTTPTests(unittest.TestCase):
 @classmethod
 def setUpClass(cls):
  cls.tmp=tempfile.TemporaryDirectory();cls.original=server.JOBS;server.JOBS=Path(cls.tmp.name)
  cls.http=server.ThreadingHTTPServer(('127.0.0.1',0),server.Handler);threading.Thread(target=cls.http.serve_forever,daemon=True).start();cls.base=f'http://127.0.0.1:{cls.http.server_port}'
 @classmethod
 def tearDownClass(cls):cls.http.shutdown();cls.http.server_close();server.JOBS=cls.original;cls.tmp.cleanup()
 def request(self,path,data=None,headers=None):
  req=urllib.request.Request(self.base+path,data=json.dumps(data).encode() if data is not None else None,headers=headers or {})
  return urllib.request.urlopen(req,timeout=10)
 def test_unicode_pdf_route(self):
  jid,path=server.new_job();(path/'中文鼓谱.pdf').write_bytes(b'%PDF-test')
  with self.request('/assets/'+jid+'/'+urllib.parse.quote('中文鼓谱.pdf')) as r:self.assertEqual(r.status,200);self.assertEqual(r.read(),b'%PDF-test')
 def test_cross_origin_mutation_is_forbidden(self):
  with self.assertRaises(urllib.error.HTTPError) as cm:self.request('/api/import-url',{'url':'BV1Example02'},{'X-App-Token':server.TOKEN,'Origin':'https://unrelated.example'})
  self.assertEqual(cm.exception.code,403)
 def test_stale_changes_are_rejected(self):
  jid,path=server.new_job();state=server.get_state(jid);state.update(status='review',rows=[]);server.put_state(path,state)
  with self.assertRaises(urllib.error.HTTPError) as cm:self.request('/api/jobs/'+jid+'/review-clear',{'revision':0},{'X-App-Token':server.TOKEN})
  self.assertEqual(cm.exception.code,409)
 def test_failed_import_keeps_original_url_before_worker_starts(self):
  with patch.object(server,'analyze') as analyze:
   with self.request('/api/import-url',{'url':'https://www.bilibili.com/video/BV1Example01/'},{'X-App-Token':server.TOKEN}) as r:jid=json.load(r)['id']
   state=server.get_state(jid);self.assertEqual(state['source_input'],'https://www.bilibili.com/video/BV1Example01/')
   analyze.assert_called_once()
 def test_retry_uses_same_job_and_preserved_url(self):
  jid,path=server.new_job();state=server.get_state(jid);state.update(status='error',source_input='BV1Example01',error='connection interrupted');server.put_state(path,state)
  (path/'source.mp4.part').write_bytes(b'partial')
  with self.request('/api/jobs/'+jid) as r:info=json.load(r)
  self.assertTrue(info['video_retry_available']);self.assertEqual(info['downloaded_bytes'],7)
  with patch.object(server,'analyze') as analyze:
   with self.request('/api/jobs/'+jid+'/retry-import',{'revision':state['revision']},{'X-App-Token':server.TOKEN}) as r:result=json.load(r)
   self.assertEqual(result['id'],jid);self.assertEqual(result['status'],'queued');analyze.assert_called_once_with(jid,url='BV1Example01',source=None)
  self.assertEqual((path/'source.mp4.part').read_bytes(),b'partial')
 def test_review_change_invalidates_previous_pdf_preview(self):
  jid,path=server.new_job();state=server.get_state(jid);state.update(status='ready',rows=[],pdf='old.pdf',previews=['preview/old.png']);server.put_state(path,state)
  with self.request('/api/jobs/'+jid+'/review-clear',{'revision':state['revision']},{'X-App-Token':server.TOKEN}) as r:changed=json.load(r)
  self.assertIsNone(changed['pdf']);self.assertEqual(changed['previews'],[])
 def test_task_path_cannot_escape(self):
  jid,path=server.new_job()
  with self.assertRaises(urllib.error.HTTPError) as cm:self.request('/assets/'+jid+'/%2e%2e/%2e%2e/server.py')
  self.assertEqual(cm.exception.code,404)

if __name__=='__main__':unittest.main()
