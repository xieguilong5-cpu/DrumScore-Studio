import json,sys,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import engine

class ResumableDownload(unittest.TestCase):
    def setUp(self):self.tmp=tempfile.TemporaryDirectory();self.job=Path(self.tmp.name);self.urls=['https://example.bilivideo.com/video.mp4']
    def tearDown(self):self.tmp.cleanup()
    def test_interrupted_transfer_resumes_without_discarding_bytes(self):
        offsets=[]
        def transfer(url,path,*args):
            offsets.append(path.stat().st_size if path.exists() else 0)
            if len(offsets)==1:
                path.write_bytes(b'first');raise engine.MediaTransferError('connection reset',18,'200')
            self.assertEqual(path.read_bytes(),b'first')
            with path.open('ab') as f:f.write(b'-tail')
            return '206'
        with patch.object(engine,'_transfer_media',side_effect=transfer),patch.object(engine,'validate_download') as validate:
            out=engine.download_media(self.job,self.urls,10,[],lambda *a:None)
        self.assertEqual(offsets,[0,5]);self.assertEqual(out.read_bytes(),b'first-tail');validate.assert_called_once()
        self.assertFalse((self.job/'source.mp4.part').exists())
    def test_legacy_truncated_mp4_is_migrated_to_a_resumable_partial(self):
        (self.job/'source.mp4').write_bytes(b'first')
        def transfer(url,path,*args):
            self.assertEqual(path.read_bytes(),b'first');path.write_bytes(b'first-tail');return '206'
        with patch.object(engine,'_transfer_media',side_effect=transfer),patch.object(engine,'validate_download'):
            out=engine.download_media(self.job,self.urls,10,[],lambda *a:None)
        self.assertEqual(out.read_bytes(),b'first-tail')
    def test_exhausted_retry_keeps_partial_and_never_publishes_it(self):
        def transfer(url,path,*args):path.write_bytes(b'first');raise engine.MediaTransferError('reset',56,'200')
        with patch.object(engine,'_transfer_media',side_effect=transfer),patch.object(engine,'validate_download') as validate:
            with self.assertRaisesRegex(engine.ScoreError,'继续下载'):engine.download_media(self.job,self.urls,10,[],lambda *a:None)
        validate.assert_not_called();self.assertFalse((self.job/'source.mp4').exists());self.assertEqual((self.job/'source.mp4.part').read_bytes(),b'first')
    def test_cancellation_remains_a_cancellation_and_retains_partial(self):
        def transfer(url,path,*args):path.write_bytes(b'first');raise engine.Cancelled('cancelled')
        with patch.object(engine,'_transfer_media',side_effect=transfer):
            with self.assertRaises(engine.Cancelled):engine.download_media(self.job,self.urls,10,[],lambda *a:None)
        self.assertEqual((self.job/'source.mp4.part').read_bytes(),b'first')
    def test_curl_success_with_short_body_is_not_accepted(self):
        bodies=iter([b'first',b'first-tail'])
        def transfer(url,path,*args):path.write_bytes(next(bodies));return '200'
        with patch.object(engine,'_transfer_media',side_effect=transfer),patch.object(engine,'validate_download') as validate:
            out=engine.download_media(self.job,self.urls,10,[],lambda *a:None)
        self.assertEqual(out.stat().st_size,10);validate.assert_called_once()
    def test_complete_but_corrupt_body_is_quarantined_before_replacement(self):
        (self.job/'source.mp4.part').write_bytes(b'corrupt-xx')
        def transfer(url,path,*args):path.write_bytes(b'first-tail');return '200'
        with patch.object(engine,'_transfer_media',side_effect=transfer),patch.object(engine,'validate_download',side_effect=[engine.ScoreError('decode error'),None]):
            out=engine.download_media(self.job,self.urls,10,[],lambda *a:None)
        self.assertEqual(out.read_bytes(),b'first-tail');self.assertEqual(len(list(self.job.glob('source.invalid-*.part'))),1)


class MirrorSpeedTests(unittest.TestCase):
    def test_a_slow_mirror_is_left_for_the_next_one(self):
        import tempfile
        from unittest.mock import patch
        calls=[]
        def transfer(url,partial,headers,expected,progress,min_speed=1024,speed_time=25):
            calls.append((url,min_speed))
            if url=='https://slow/v':
                partial.write_bytes(b'x'*40);raise engine.MediaTransferError('slow',28,'200')
            with open(partial,'ab') as f:f.write(b'y'*60)
            return '206'
        with tempfile.TemporaryDirectory() as tmp,patch.object(engine,'_transfer_media',transfer),patch.object(engine,'validate_download',lambda p:None):
            out=engine.download_media(tmp,['https://slow/v','https://fast/v'],100,[],lambda n,m:None)
            self.assertEqual(out.read_bytes(),b'x'*40+b'y'*60)  # resumed, nothing lost
        self.assertEqual(calls,[('https://slow/v',150_000),('https://fast/v',150_000)])
    def test_a_single_address_is_not_held_to_a_speed(self):
        import tempfile
        from unittest.mock import patch
        calls=[]
        def transfer(url,partial,headers,expected,progress,min_speed=1024,speed_time=25):
            calls.append(min_speed);partial.write_bytes(b'z'*10);return '200'
        with tempfile.TemporaryDirectory() as tmp,patch.object(engine,'_transfer_media',transfer),patch.object(engine,'validate_download',lambda p:None):
            engine.download_media(tmp,['https://only/v'],10,[],lambda n,m:None)
        self.assertEqual(calls,[1024])

class Validation(unittest.TestCase):
    def test_a_truncated_video_fails_the_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            whole=Path(tmp)/'whole.mp4';cut=Path(tmp)/'cut.mp4'
            engine.run([engine.FFMPEG,'-v','error','-f','lavfi','-i','testsrc=size=320x240:rate=25:duration=4','-c:v','libx264','-movflags','+faststart',str(whole),'-y'],60)
            engine.validate_download(whole)
            cut.write_bytes(whole.read_bytes()[:whole.stat().st_size//2])
            with self.assertRaises(engine.ScoreError):engine.validate_download(cut)
