import datetime as dt
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch

spec=importlib.util.spec_from_file_location('runner',Path(__file__).resolve().parents[1]/'social/runner.py')
r=importlib.util.module_from_spec(spec); spec.loader.exec_module(r)

class SocialCloudTests(unittest.TestCase):
    def test_weekly_slots_and_jst(self):
        now=dt.datetime(2026,11,1,0,tzinfo=dt.timezone.utc)
        slots=r.target_slots(now,7)
        regular=[s for s in slots if s[1]=='post']
        reels=[s for s in slots if s[1]=='reel']
        self.assertEqual(len(regular),14)
        self.assertEqual(len(reels),3)
        self.assertEqual({s[3].astimezone(r.JST).hour for s in regular},{21})
        self.assertEqual({s[3].astimezone(r.JST).hour for s in reels},{15})
        self.assertTrue(all(s[2]=='instagram' for s in reels))

    def test_existing_slot_blocks_reposting(self):
        stamp=r.due(dt.date(2026,11,2),21)
        existing={'channelId':'ig','dueAt':'2026-11-02T12:00:00Z','status':'scheduled'}
        self.assertTrue(r.same_slot(existing,'ig',stamp))
        existing['status']='sent'
        self.assertTrue(r.same_slot(existing,'ig',stamp))
        self.assertFalse(r.same_slot(existing,'threads',stamp))

    def test_reviewed_historical_error_does_not_mask_other_failures(self):
        now=dt.datetime(2026,12,23,6,9,tzinfo=dt.timezone.utc)
        key='2026-12-14/reel/instagram'
        config={'instagram':'ig','threads':'th','nonblocking_historical_errors':{key:'old'}}
        post={'id':'old','channelId':'ig','status':'error','dueAt':'2026-12-14T06:00:00Z','externalLink':None}
        state={'journal':{key:{'id':'old','status':'error','dueAt':'2026-12-14T06:00:00+00:00','url':None}}}
        self.assertTrue(r.is_nonblocking_historical_error(post,state,config,now))
        for changes in ({'id':'new'}, {'channelId':'th'}, {'dueAt':'2026-12-23T06:00:00Z'},
                        {'externalLink':'https://example.com'}, {'status':'sent'}, {'dueAt':None}):
            with self.subTest(changes=changes):
                self.assertFalse(r.is_nonblocking_historical_error({**post,**changes},state,config,now))
        self.assertFalse(r.is_nonblocking_historical_error(post,{'journal':{}},config,now))
        self.assertFalse(r.is_nonblocking_historical_error(post,state,config,dt.datetime(2026,12,15,tzinfo=dt.timezone.utc)))
        self.assertEqual(state['journal'][key]['status'],'error')

    def test_monitor_preserves_old_error_but_fails_on_new_error(self):
        import tempfile
        key='2026-12-14/reel/instagram'
        config={'enabled':True,'cloudflare_free_plan_confirmed':True,'instagram':'ig','threads':'th',
                'nonblocking_historical_errors':{key:'old'}}
        old={'id':'old','channelId':'ig','status':'error','dueAt':'2026-12-14T06:00:00Z','externalLink':None}
        new={'id':'new','channelId':'th','status':'error','dueAt':'2026-12-23T06:00:00Z','externalLink':None}
        state={'journal':{key:{'id':'old','status':'error','dueAt':old['dueAt'],'url':None}}}
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); (root/'social').mkdir()
            with patch.object(r,'ROOT',root), patch.object(r,'load',side_effect=[config,state,config,state]), \
                 patch.object(r,'channels',return_value={'instagram':{'id':'ig'},'threads':{'id':'th'}}), \
                 patch.object(r,'fetch_posts',side_effect=[[old],[old,new]]), \
                 patch.object(r,'refresh_scheduled_links'), patch.object(r,'persist'), \
                 patch.object(r,'graphql') as graphql:
                r.run(monitor_only=True)
                self.assertEqual(state['journal'][key]['status'],'error')
                with self.assertRaisesRegex(RuntimeError,'Buffer publishing error: new'):
                    r.run(monitor_only=True)
                graphql.assert_not_called()

    def content(self):
        return {'title':'相談前のメモ','body':'相談で伝えたいことを、分かる範囲でメモしてみましょう。まだ分からないことも、質問として書き留めておくと振り返りやすくなります。',
                'slides':['相談前にメモを','困りごとを整理','質問をまとめる','プロフィールの公式サイトへ']}

    def test_unapproved_claim_rejected(self):
        item=self.content(); item['body']+='必ず解決します。'
        with self.assertRaises(ValueError): r.validate(item,[])

    def test_duplicate_content_rejected(self):
        item=self.content()
        with self.assertRaises(ValueError): r.validate(item,[item['body']])

    def test_valid_content_and_caption_fit_threads(self):
        item=self.content(); r.validate(item,[])
        self.assertLess(len(item['body']+'\n\n'+r.FOOTER),500)

    def test_four_short_slides_only(self):
        item=self.content(); item['slides'].append('追加')
        with self.assertRaises(ValueError): r.validate(item,[])

    def test_structured_ai_response(self):
        item=self.content()
        with patch.dict(r.os.environ,{'CLOUDFLARE_ACCOUNT_ID':'example','CLOUDFLARE_API_TOKEN':'example'}), patch.object(r,'request_json',return_value={'success':True,'result':{'response':item}}):
            self.assertEqual(r.generate({'topics':['相談準備'],'model':'example'},dt.date(2026,11,4),'post',[]),item)

    def test_invalid_generation_uses_validated_fallback(self):
        with patch.object(r, '_generate_once', side_effect=ValueError('Unapproved claim')):
            item = r.generate({'topics':['相談準備']}, dt.date(2026,11,11), 'post', [])
        self.assertEqual(r.validate(item, []), item)

    def test_fallback_skips_recent_duplicate_and_exhausts_safely(self):
        history = [body for _, body, *_ in r.SAFE_DRAFTS]
        with patch.object(r, '_generate_once', side_effect=ValueError('bad')):
            with self.assertRaises(ValueError):
                r.generate({}, dt.date(2026,11,11), 'post', history)

    def test_retired_generation_endpoint_uses_reviewed_copy(self):
        error = r.RequestStatusError(410, 'unknown')
        with patch.object(r, '_generate_once', side_effect=error) as generate:
            item = r.generate({}, dt.date(2026, 12, 3), 'post', [])
        self.assertEqual(generate.call_count, 1)
        self.assertEqual(r.validate(item, []), item)
        self.assertNotEqual(item['slides'][1], item['slides'][2])

    def test_network_failure_is_not_retried(self):
        with patch.object(r, '_generate_once', side_effect=RuntimeError('HTTP 429')) as generate:
            with self.assertRaises(RuntimeError):
                r.generate({}, dt.date(2026,11,11), 'post', [])
            self.assertEqual(generate.call_count, 1)

    def test_illustrated_post_is_portrait_and_image_rich(self):
        from PIL import Image
        path=r.render(self.content(),r.ROOT/'.test-artifacts/post','post')
        with Image.open(path) as im:
            self.assertGreaterEqual(im.width,1080)
            self.assertAlmostEqual(im.width/im.height,0.8,places=2)
            sample=im.resize((108,135)).convert('RGB')
            self.assertGreater(len(set(sample.getdata())),2000)
            nearly_white=sum(min(p)>235 for p in sample.getdata())
            self.assertLess(nearly_white/(108*135),0.10)

    def test_missing_illustration_never_falls_back_to_text_card(self):
        with patch.object(r,'ROOT',r.ROOT/'.test-artifacts/missing'):
            with self.assertRaises(RuntimeError):
                r.render(self.content(),r.ROOT/'out','post')

if __name__=='__main__': unittest.main()

