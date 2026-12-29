import datetime as dt, importlib.util, json, tempfile, unittest
from pathlib import Path
from unittest.mock import patch, MagicMock
from urllib.error import HTTPError, URLError
HERE=Path(__file__).resolve()
SOURCE=HERE.parents[1]/'social/lcj_runner.py'
if not SOURCE.exists(): SOURCE=HERE.parent/'lcj_runner.py'
spec=importlib.util.spec_from_file_location('lcj',SOURCE)
lcj=importlib.util.module_from_spec(spec);spec.loader.exec_module(lcj)

class Safeguards(unittest.TestCase):
    def test_photo_selection_prefers_theme_without_cross_platform_repeats(self):
        photo = {'file':'station.jpg','source':'https://example.com/station','tag':'rail'}
        duplicate = dict(photo,file='station-crop.jpg')
        fallback = {'file':'garden.jpg','source':'https://example.com/garden','tag':'garden'}
        library = [fallback,photo,duplicate]
        self.assertEqual(lcj.choose_photo(library,{},('rail',)),photo)
        journal = {'2026-11-19/instagram':photo | {'photo':photo['file'],'status':'sent'}}
        self.assertEqual(lcj.choose_photo(library,journal,('rail',),planned=duplicate),fallback)
        journal['2026-11-19/threads'] = {'photo':'earlier.jpg','additional_sources':[fallback['source']+'/']}
        with self.assertRaisesRegex(RuntimeError,'all are already used'):
            lcj.choose_photo(library,journal,('rail',))

    def test_due_window_jst(self):
        for hour,expected in [(4,False),(5,True),(14,True),(15,False),(23,False)]:
            self.assertEqual(lcj.due(dt.datetime(2026,11,13,hour,tzinfo=dt.timezone.utc)),expected)
    def test_uncertain_outcome_never_resends(self):
        now=dt.datetime(2026,11,13,5,tzinfo=dt.timezone.utc)
        for status in ['preparing','publishing','unknown']:
            state={'journal':{'2026-11-13/instagram':{'status':status}}}
            with patch.object(lcj,'today_posts',return_value=[]),patch.object(lcj,'graph') as call:
                with self.assertRaises(RuntimeError): lcj.publish_one('instagram','x','id',state,now,[],[])
                call.assert_not_called()
    def test_sent_never_resends(self):
        state={'journal':{'2026-11-13/instagram':{'status':'sent'}}}
        with patch.object(lcj,'today_posts') as remote:
            lcj.publish_one('instagram','x','id',state,dt.datetime(2026,11,13,5,tzinfo=dt.timezone.utc),[],[])
            remote.assert_not_called()
    def test_remote_post_blocks_duplicate(self):
        state={'journal':{}}
        with patch.object(lcj,'today_posts',return_value=[{'id':'p','permalink':'https://example.com/p'}]),patch.object(lcj,'persist'),patch.object(lcj,'graph') as mutate:
            lcj.publish_one('instagram','x','id',state,dt.datetime(2026,11,13,5,tzinfo=dt.timezone.utc),[],[])
            self.assertEqual(state['journal']['2026-11-13/instagram']['status'],'observed_external')
            mutate.assert_not_called()
    def test_reviewed_threads_fit(self):
        path=HERE.parents[1]/'social/lcj/topics.json'
        if not path.exists(): path=HERE.parent/'topics.json'
        for topic in json.loads(path.read_text(encoding='utf8')):
            self.assertLessEqual(len(lcj.caption(topic,'threads',dt.date(2026,11,13))),500)
    def test_today_uses_jst(self):
        posts={'data':[{'id':'p','timestamp':'2026-11-12T15:30:00+0000'}]}
        with patch.object(lcj,'graph',return_value=posts):
            self.assertEqual(len(lcj.today_posts('instagram','x','id',dt.date(2026,11,13))),1)


class AutomaticPhotoSupply(unittest.TestCase):
    def page(self, pageid=123, name='CC BY-SA 4.0', license_url='https://creativecommons.org/licenses/by-sa/4.0', restrictions=''):
        fields={'LicenseShortName':name,'LicenseUrl':license_url,
                'Artist':'<b>Photographer</b>','Credit':'<span>Own work</span>','Restrictions':restrictions}
        return {'pageid':pageid,'title':'File:Mount Fuji from Lake Kawaguchi.jpg','imageinfo':[{
            'mime':'image/jpeg','thumbwidth':960,'thumbheight':640,'sha1':'a'*39+str(pageid%10),
            'thumburl':'https://thumb.wikimedia.org/photo.jpg',
            'extmetadata':{k:{'value':v} for k,v in fields.items()}
        }]}

    def test_rejects_unapproved_license_and_restrictions(self):
        day=dt.date(2026,12,23)
        for page in [self.page(name='CC BY-NC 4.0',license_url='https://creativecommons.org/licenses/by-nc/4.0'),
                     self.page(name='CC BY-SA 4.0',license_url='https://example.net/'),
                     self.page(restrictions='personality rights')]:
            self.assertIsNone(lcj.commons_candidate(page,'rural','Mount Fuji from Lake Kawaguchi',day))
        accepted=lcj.commons_candidate(self.page(), 'rural','Mount Fuji from Lake Kawaguchi',day)
        self.assertTrue(lcj.valid_photo_license(accepted))
        self.assertEqual(accepted['attribution'],'Photographer')
        self.assertEqual(accepted['license_name'],'CC BY-SA 4.0')

    def test_rejects_nonscenery_title(self):
        page=self.page()
        page['title']='File:Portrait of a woman at Mount Fuji.jpg'
        self.assertIsNone(lcj.commons_candidate(page,'rural','Mount Fuji from Lake Kawaguchi',dt.date(2026,12,23)))

    def test_replenishes_only_unused_licensed_photo_and_persists(self):
        now=dt.datetime(2026,12,23,6,tzinfo=dt.timezone.utc)
        photo=lcj.commons_candidate(self.page(123),'rural','Mount Fuji from Lake Kawaguchi',now.date())
        state={'journal':{'previous':{'photo':photo['file'],'source':photo['source']}}}
        reply={'query':{'pages':[self.page(123),self.page(124)]}}
        with tempfile.TemporaryDirectory() as tmp, patch.object(lcj,'BASE',Path(tmp)), \
             patch.object(lcj,'SCENERY',(('rural','Mount Fuji from Lake Kawaguchi'),)), \
             patch.object(lcj,'commons_request',return_value=reply), \
             patch.object(lcj,'photo_bytes',return_value=b'photo') as download, patch.object(lcj,'persist') as persist:
            result=lcj.replenish_photos([],state,now,target=1)
            self.assertEqual([p['file'] for p in result],['lcj-commons-124.jpg'])
            self.assertTrue((Path(tmp)/'media'/'lcj-commons-124.jpg').is_file())
            self.assertEqual(json.loads((Path(tmp)/'photo-library.json').read_text()),result)
            download.assert_called_once();persist.assert_called_once()

    def test_no_download_with_adequate_stock(self):
        pack=[{'file':str(i),'source':'https://example.com/'+str(i)} for i in range(lcj.PHOTO_LOW)]
        with patch.object(lcj,'commons_request') as request:
            self.assertEqual(lcj.replenish_photos(pack,{'journal':{}},dt.datetime.now(dt.timezone.utc)),pack)
            request.assert_not_called()

    def test_credit_and_threads_length(self):
        day=dt.date(2026,12,23)
        photo=lcj.commons_candidate(self.page(), 'rural','Mount Fuji from Lake Kawaguchi',day)
        photo['attribution']='A'*55
        topics=json.loads((HERE.parents[1]/'social/lcj/topics.json').read_text())
        for topic in topics:
            for platform in ('threads','instagram'):
                text=lcj.caption_with_photo(topic,platform,day,photo)
                self.assertIn(photo['attribution'],text)
                self.assertIn(photo['source'],text)
                self.assertIn(photo['license'],text)
                if platform=='threads':self.assertLessEqual(len(text),500)

class StoryChecks(unittest.TestCase):
    def test_library_cannot_cycle(self):
        stories=lcj.load(lcj.BASE/'trip-stories.json',[])
        self.assertGreaterEqual(len(stories),30)
        history={}
        for i,story in enumerate(stories):
            self.assertEqual(lcj.fresh_topic(stories,history,'threads'),story)
            history[str(i)+'/threads']={'story':story['id'],'text':story['short']}
        with self.assertRaises(RuntimeError):lcj.fresh_topic(stories,history,'threads')
        self.assertEqual(lcj.fresh_topic(stories,history,'instagram'),stories[0])

    def test_source_survives_photo_credit(self):
        day=dt.date(2026,12,25)
        photo=dict(provider='wikimedia-commons',attribution='X'*55,source='https://commons.wikimedia.org/?curid=123456789',license_name='CC BY-SA 4.0',license='https://creativecommons.org/licenses/by-sa/4.0/')
        for story in lcj.load(lcj.BASE/'trip-stories.json',[]):
            caption=lcj.caption_with_photo(story,'threads',day,photo)
            self.assertIn(photo['source'],caption)
            self.assertLessEqual(len(caption),500)
            if story['product']=='-':
                self.assertNotIn('gumroad.com',caption)
            else:
                self.assertIn('/l/'+story['product']+'?utm_source=threads&utm_medium=social&utm_campaign=trip261225',caption)

class ReadRecovery(unittest.TestCase):
    def http(self,code,headers=None):
        return HTTPError('https://example.invalid',code,'test',headers or {},None)

    def test_503_read_recovers(self):
        action=MagicMock(side_effect=[self.http(503),self.http(502),'ok'])
        with patch.object(lcj.time,'sleep') as pause:
            self.assertEqual(lcj.retry_read(action),'ok')
        self.assertEqual(action.call_count,3)
        self.assertEqual([c.args[0] for c in pause.call_args_list],[2,4])

    def test_429_respects_retry_after(self):
        action=MagicMock(side_effect=[self.http(429,{'Retry-After':'7'}),'ok'])
        with patch.object(lcj.time,'sleep') as pause:
            self.assertEqual(lcj.retry_read(action),'ok')
        pause.assert_called_once_with(7)

    def test_permanent_read_error_is_not_retried(self):
        action=MagicMock(side_effect=self.http(401))
        with patch.object(lcj.time,'sleep') as pause,self.assertRaises(HTTPError):
            lcj.retry_read(action)
        action.assert_called_once();pause.assert_not_called()

    def test_transient_read_exhaustion_is_not_success(self):
        action=MagicMock(side_effect=URLError('network'))
        with patch.object(lcj.time,'sleep'),self.assertRaises(URLError):
            lcj.retry_read(action)
        self.assertEqual(action.call_count,3)

    def test_meta_mutation_and_token_refresh_are_never_retried(self):
        for values,read_retry in [({'creation_id':'container'},True),(None,False)]:
            with patch.object(lcj,'urlopen',side_effect=self.http(503)) as open_url,patch.object(lcj.time,'sleep') as pause:
                with self.assertRaisesRegex(RuntimeError,'Meta API HTTP 503'):
                    lcj.api('https://example.invalid/','endpoint','token',values,read_retry=read_retry)
                open_url.assert_called_once();pause.assert_not_called()

    def test_missing_permalink_is_recovered_without_new_post(self):
        now=dt.datetime(2026,12,29,5,tzinfo=dt.timezone.utc)
        state={'journal':{'2026-12-29/instagram':{'status':'sent','id':'posted'}}}
        with patch.object(lcj,'today_posts') as history,patch.object(lcj,'persist'),patch.object(lcj,'graph',return_value={'permalink':'https://example.invalid/post'}) as graph:
            lcj.publish_one('instagram','token','owner',state,now,[],[])
        history.assert_not_called()
        graph.assert_called_once_with('posted?fields=id,permalink','token')

    def test_preparation_before_window_never_publishes(self):
        now=dt.datetime(2026,12,29,2,30,tzinfo=dt.timezone.utc)
        topics=lcj.load(lcj.BASE/'trip-stories.json',[])
        def load(path,default):
            if path.name=='config.json': return {'enabled':True}
            if path.name=='trip-stories.json': return topics
            return {'journal':{}}
        with patch.object(lcj.dt,'datetime',wraps=dt.datetime) as clock,patch.object(lcj,'load',side_effect=load),patch.object(lcj,'accounts',return_value=('ig','th','id')),patch.object(lcj,'capture_insights'),patch.object(lcj,'media',return_value=[]),patch.object(lcj,'replenish_photos',return_value=[]) as replenish,patch.object(lcj,'publish_one') as publish:
            clock.now.return_value=now
            lcj.main('publish')
        replenish.assert_called_once();publish.assert_not_called()

    def test_media_503_recovers_before_single_create(self):
        now=dt.datetime(2026,12,29,5,tzinfo=dt.timezone.utc)
        state={'journal':{}}
        topic={'id':'id','tag':'garden','product':'-','short':'Hello','body':'Hello'}
        photo={'file':'photo.jpg','source':'https://example.invalid/photo','tag':'garden'}
        response=MagicMock()
        response.__enter__.return_value.status=200
        response.__enter__.return_value.headers={'Content-Type':'image/jpeg'}
        with patch.object(lcj,'today_posts',return_value=[]),patch.object(lcj,'load',return_value={}),patch.object(lcj,'persist'),patch.object(lcj.time,'sleep'),patch.object(lcj,'urlopen',side_effect=[self.http(503),response]) as open_url,patch.object(lcj,'graph',side_effect=[{'id':'container'},{'status_code':'FINISHED'},{'id':'published'},{'permalink':'https://example.invalid/post'}]) as graph:
            lcj.publish_one('instagram','token','owner',state,now,[topic],[photo])
        self.assertEqual(open_url.call_count,2)
        self.assertEqual(len([call for call in graph.call_args_list if call.args[0]=='owner/media']),1)
        self.assertEqual(len([call for call in graph.call_args_list if call.args[0]=='owner/media_publish']),1)
        self.assertEqual(state['journal']['2026-12-29/instagram']['status'],'sent')

if __name__=='__main__':unittest.main()
