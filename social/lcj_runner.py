"""Little Compass Japan only. Durable, fail-closed daily publishing journal."""
import argparse, base64, datetime as dt, hashlib, json, os, re, subprocess, time
from html.parser import HTMLParser
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.parse import urlencode, urlparse
from urllib.error import HTTPError, URLError
from http.client import IncompleteRead, RemoteDisconnected

ROOT=Path(__file__).resolve().parents[1]
BASE=ROOT/'social/lcj'
STATE=BASE/'state.json'
JST=dt.timezone(dt.timedelta(hours=9))
USERNAME='littlecompassjapan'
IG='17841427674452731'
REPO='michikazutsuruta-design/sashiosae-rescue-test'
FREE='https://littlecompassjapan.gumroad.com/l/japan-with-ease-free'

# Curated Commons landscape categories (Japan only). Category members are browsed,
# not free-form scraped from search engines. Photos and licenses are checked on acquisition.
COMMONS_API='https://commons.wikimedia.org/w/api.php'
COMMONS_UA='LittleCompassJapanPhotoSupply/1.0 (https://littlecompassjapan.gumroad.com/)'
SCENERY=(
    ('rural','Mount Fuji from Lake Kawaguchi'), ('winter','Mount Fuji from Lake Yamanaka'),
    ('rural','Kamikochi'), ('rural','Shirakawa-go'), ('garden','Japanese gardens in Japan'),
    ('garden','Bamboo forests in Japan'), ('rural','Lake Towada'), ('coast','Lake Mashū'),
    ('coast','Cape Kamui'), ('winter','Mount Yotei'), ('rural','Nachi Falls'),
    ('coast','Shiretoko Peninsula'), ('rural','Mount Aso'),
)
# Only explicit modern Creative Commons licenses allowing commercial redistribution.
# BY-SA photos are resized only, and the copy is credited and kept under the same license.
COMMONS_LICENSES={
    'CC0':'https://creativecommons.org/publicdomain/zero/1.0/',
    'CC BY 4.0':'https://creativecommons.org/licenses/by/4.0/',
    'CC BY-SA 4.0':'https://creativecommons.org/licenses/by-sa/4.0/',
}
PHOTO_LOW=10
PHOTO_TARGET=16
MAX_IMAGE=8*1024*1024

class _MetadataText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts=[]
    def handle_data(self,data):
        self.parts.append(data)

def plain_metadata(value):
    parser=_MetadataText()
    parser.feed(value or '')
    return ' '.join(''.join(parser.parts).split())

def safe_https(url,hosts):
    try:
        parsed=urlparse(url)
        return parsed.scheme=='https' and parsed.netloc in hosts and not parsed.username
    except (TypeError,ValueError):
        return False

# Retry only read-only requests. Never retry Meta create/publish mutations
# or an uncertain previous mutation. Do not expose URLs, response bodies or tokens.
_TRANSIENT_HTTP={408,425,429,500,502,503,504}
def retry_read(action, *, attempts=3):
    for attempt in range(attempts):
        try:
            return action()
        except HTTPError as error:
            if error.code not in _TRANSIENT_HTTP or attempt+1==attempts:
                raise
            delay=2**(attempt+1)
            after=error.headers.get('Retry-After') if error.headers else None
            if after and str(after).isdigit():
                delay=max(delay,min(int(after),15))
            kind='HTTP '+str(error.code)
        except (URLError,TimeoutError,ConnectionError,IncompleteRead,RemoteDisconnected) as error:
            if attempt+1==attempts:
                raise
            delay=2**(attempt+1)
            kind=type(error).__name__
        print(f'Read temporarily unavailable ({kind}); retry {attempt+2}/{attempts} in {delay}s')
        time.sleep(delay)

def commons_request(params):
    data={'action':'query','format':'json','formatversion':2,'maxlag':5,**params}
    request=Request(COMMONS_API+'?'+urlencode(data),headers={'User-Agent':COMMONS_UA})
    def read():
        with urlopen(request,timeout=15) as response:
            return json.load(response)
    result=retry_read(read,attempts=2)
    if 'error' in result:
        raise RuntimeError('Commons API temporarily unavailable: '+str(result['error'].get('code','error')))
    return result

def commons_candidate(page,tag,category,day):
    info=(page.get('imageinfo') or [{}])[0]; meta=info.get('extmetadata',{})
    def value(key):
        return meta.get(key,{}).get('value','')
    pageid=page.get('pageid')
    title=plain_metadata(page.get('title',''))
    if not isinstance(pageid,int) or pageid<=0 or not title.lower().endswith(('.jpg','.jpeg')):
        return None
    if re.search(r'\b(map|diagram|illustration|drawing|painting|montage|collage|portrait|selfie|poster|logo|stamp|screenshot|people|person|man|woman|child|children|group|crowd|model|statue|signboard|signage)\b',title,re.I):
        return None
    if not scenic({'title':title}): return None
    if info.get('mime')!='image/jpeg' or plain_metadata(value('Restrictions')):
        return None
    # Accept photographers' own uploads only, avoiding second-hand licensing claims.
    if plain_metadata(value('Credit'))!='Own work':
        return None
    name=plain_metadata(value('LicenseShortName'))
    license_url=COMMONS_LICENSES.get(name)
    declared=value('LicenseUrl').replace('http://','https://',1).rstrip('/')
    if not license_url or declared not in (license_url.rstrip('/'),license_url+'deed.en'):
        return None
    author=plain_metadata(value('Artist'))
    attribution=plain_metadata(value('Attribution')) or author
    # Required attribution must fit both social platforms, never truncate author names.
    if not author or not attribution or len(attribution)>55 or len(author)>80:
        return None
    if attribution.startswith('Photo by '):
        attribution=attribution[len('Photo by '):]
    width,height=info.get('thumbwidth',0),info.get('thumbheight',0)
    if not isinstance(width,int) or not isinstance(height,int) or width<640 or height<480:
        return None
    if not .8<=width/height<=1.91:
        return None
    thumb=info.get('thumburl','')
    if not safe_https(thumb,{'upload.wikimedia.org','thumb.wikimedia.org'}):
        return None
    sha=info.get('sha1','')
    if not re.fullmatch(r'[0-9a-z]{31,40}',sha):
        return None
    return {
        'file':f'lcj-commons-{pageid}.jpg','tag':tag,
        'source':f'https://commons.wikimedia.org/?curid={pageid}',
        'title':title,'author':author,'attribution':attribution,
        'license':license_url,'license_name':name,'checked_at':day.isoformat(),
        'commercial_use':True,'modification_allowed':True,
        'attribution_required':name!='CC0','provider':'wikimedia-commons',
        'category':category,'sha1':sha,'thumbnail_url':thumb,'resized':True,
    }

def valid_photo_license(item):
    if not (item.get('source') and item.get('author') and item.get('checked_at')
            and item.get('commercial_use') is True and item.get('modification_allowed') is True):
        return False
    if item.get('license')=='https://unsplash.com/license':
        return True
    return (item.get('provider')=='wikimedia-commons'
            and item.get('license_name') in COMMONS_LICENSES
            and item.get('license')==COMMONS_LICENSES[item['license_name']]
            and re.fullmatch(r'https://commons\.wikimedia\.org/\?curid=[1-9][0-9]*',item['source'])
            and bool(item.get('attribution')) and len(item['attribution'])<=55
            and item.get('resized') is True)

def photo_bytes(item):
    url=item['thumbnail_url']
    if not safe_https(url,{'upload.wikimedia.org','thumb.wikimedia.org'}):
        raise ValueError('Unexpected Commons image host')
    req=Request(url,headers={'User-Agent':COMMONS_UA})
    def read():
        with urlopen(req,timeout=20) as response:
            if (not safe_https(response.geturl(),{'upload.wikimedia.org','thumb.wikimedia.org'})
                or response.headers.get_content_type()!='image/jpeg'):
                raise ValueError('Commons image is not a JPEG')
            return response.read(MAX_IMAGE+1)
    body=retry_read(read,attempts=2)
    if len(body)>MAX_IMAGE or len(body)<1024 or not body.startswith(b'\xff\xd8') or not body.endswith(b'\xff\xd9'):
        raise ValueError('Invalid JPEG file')
    return body

def unused_photos(pack,journal):
    used_files={entry.get('photo') for entry in journal.values()}
    used_sources={entry.get('source','').rstrip('/') for entry in journal.values()}
    used_sources.update(source.rstrip('/') for entry in journal.values() for source in entry.get('additional_sources',[]))
    return [p for p in pack if scenic(p) and p['file'] not in used_files and not any(
        source.rstrip('/') in used_sources for source in [p['source'],*p.get('additional_sources',[])])]

def replenish_photos(pack,state,now,target=PHOTO_TARGET):
    journal=state.setdefault('journal',{})
    if len(unused_photos(pack,journal))>=PHOTO_LOW:
        return pack
    day=now.astimezone(JST).date()
    sources={p['source'].rstrip('/') for p in pack}
    seen_sha={p.get('sha1') for p in pack if p.get('sha1')}
    seen_sha.update(e.get('sha1') for e in journal.values() if e.get('sha1'))
    used={e.get('source','').rstrip('/') for e in journal.values()}
    used.update(s.rstrip('/') for e in journal.values() for s in e.get('additional_sources',[]))
    media_dir=BASE/'media'
    media_dir.mkdir(parents=True,exist_ok=True)
    cursors=state.setdefault('photo_cursors',{})
    offset=day.toordinal()%len(SCENERY)
    added=0
    deadline=time.monotonic()+180
    # At most one new photo per category per pass, so the feed does not become one location.
    for tag,category in SCENERY[offset:]+SCENERY[:offset]:
        if len(unused_photos(pack,journal))>=target or time.monotonic()>=deadline:
            break
        params={'generator':'categorymembers','gcmtitle':'Category:'+category,
            'gcmtype':'file','gcmlimit':20,'prop':'imageinfo',
            'iiprop':'url|size|mime|sha1|extmetadata','iiurlwidth':960,
            'iiextmetadatafilter':'LicenseShortName|LicenseUrl|Artist|Attribution|Restrictions|Credit|ImageDescription'}
        params.update(cursors.get(category,{}))
        try:
            result=commons_request(params)
        except (OSError,ValueError,RuntimeError) as error:
            print('Commons category unavailable: '+category+' ('+type(error).__name__+')')
            continue
        found=False;attempts=0
        for page in result.get('query',{}).get('pages',[]):
            item=commons_candidate(page,tag,category,day)
            if not item or item['source'] in sources or item['source'] in used or item['sha1'] in seen_sha:
                continue
            path=media_dir/item['file']
            if path.exists():
                continue
            if attempts>=2 or time.monotonic()>=deadline:
                break
            attempts+=1
            try:
                body=photo_bytes(item)
            except (OSError,ValueError) as error:
                print('Commons photo skipped: '+type(error).__name__)
                continue
            path.write_bytes(body)
            pack.append(item)
            sources.add(item['source']);seen_sha.add(item['sha1'])
            added+=1;found=True
            print('Added licensed Japan scenery: '+item['file']+' / '+item['license_name'])
            break
        # Exhaust the current page before advancing, then cycle back only at end.
        if not found:
            next_page=result.get('continue',{})
            if next_page: cursors[category]=next_page
            else: cursors.pop(category,None)
    if added:
        path=BASE/'photo-library.json'; temp=path.with_suffix('.tmp')
        temp.write_text(json.dumps(pack,ensure_ascii=False,indent=2)+'\n',encoding='utf8')
        temp.replace(path)
    # Commit source JPEGs and manifest before Meta is asked to fetch a public URL.
    persist(state)
    print(f'LCJ photo supply: {len(unused_photos(pack,journal))} unused ({added} newly added)')
    return pack

def caption_with_photo(topic,platform,day,photo):
    original=caption(topic,platform,day)
    if photo.get('provider')!='wikimedia-commons':
        return original
    credit=f"Photo: {photo['attribution']} — {photo['license_name']} (resized)\n{photo['source']}\n{photo['license']}"
    result=original+'\n\n'+credit
    if platform=='threads' and len(result)>500:
        raise ValueError('Threads caption with required photo credit exceeds 500 characters')
    return result

def load(path, default):
    return json.loads(path.read_text(encoding='utf8')) if path.exists() else default

def persist(state):
    BASE.mkdir(parents=True,exist_ok=True)
    temp=STATE.with_suffix('.tmp')
    temp.write_text(json.dumps(state,indent=2,ensure_ascii=False),encoding='utf8')
    temp.replace(STATE)
    if os.environ.get('GITHUB_ACTIONS')!='true': return
    subprocess.run(['git','add','social/lcj'],cwd=ROOT,check=True)
    if subprocess.run(['git','diff','--cached','--quiet'],cwd=ROOT).returncode==1:
        subprocess.run(['git','commit','-m','Update Little Compass publishing journal'],cwd=ROOT,check=True)
        # Other publishing bots share main; a push can lose a race after rebase.
        # A conflicted rebase still fails closed, never overwrites another journal.
        for attempt in range(4):
            subprocess.run(['git','pull','--rebase','origin','main'],cwd=ROOT,check=True,timeout=60)
            pushed=subprocess.run(['git','push','origin','HEAD'],cwd=ROOT,timeout=60)
            if pushed.returncode==0:
                return
            if attempt==3:
                pushed.check_returncode()
            time.sleep(2**(attempt+1))

def api(host,path,token,values=None,*,read_retry=True):
    request=Request(host+path,None if values is None else urlencode(values).encode(),
                    {'Authorization':'Bearer '+token})
    readonly=values is None and read_retry
    def read():
        with urlopen(request,timeout=20 if readonly else 60) as response:
            return json.load(response)
    try:
        return retry_read(read) if readonly else read()
    except HTTPError as error:
        # Never print response bodies, URLs or credentials. Mutations are not retried.
        raise RuntimeError('Meta API HTTP '+str(error.code)+'; inspect before any retry') from None
    except (OSError,IncompleteRead,RemoteDisconnected):
        raise RuntimeError('Meta API outcome unknown; inspect before any retry') from None

def graph(path,token,values=None): return api('https://graph.facebook.com/v27.0/',path,token,values)
def threads(path,token,values=None): return api('https://graph.threads.net/v1.0/',path,token,values)

def threads_token(state,now):
    from cryptography.fernet import Fernet
    root=os.environ['LCJ_THREADS_ACCESS_TOKEN']
    cipher=Fernet(base64.urlsafe_b64encode(hashlib.sha256(('lcj-cache-v1\0'+root).encode()).digest()))
    cache=Path(os.environ.get('RUNNER_TEMP',str(BASE)))/'lcj-token-cache/token.enc'
    token=root
    if cache.exists():
        try: token=json.loads(cipher.decrypt(cache.read_bytes()))['access_token']
        except Exception: raise RuntimeError('LCJ encrypted token cache invalid') from None
    last=state.get('token_refreshed_at')
    if last and now-dt.datetime.fromisoformat(last)<dt.timedelta(days=7): return token
    # Meta requires token age >=24 hours before refresh. Bootstrap records are seeded.
    query='refresh_access_token?'+urlencode({'grant_type':'th_refresh_token','access_token':token})
    refreshed=api('https://graph.threads.net/',query,token,read_retry=False)
    candidate=refreshed['access_token']
    if threads('me?fields=id,username',candidate).get('username')!=USERNAME:
        raise RuntimeError('Refreshed token has wrong account')
    cache.parent.mkdir(parents=True,exist_ok=True)
    cache.write_bytes(cipher.encrypt(json.dumps({'access_token':candidate}).encode()))
    state['token_refreshed_at']=now.isoformat()
    state['token_expires_at']=(now+dt.timedelta(seconds=refreshed['expires_in'])).isoformat()
    persist(state)
    return candidate

def accounts(state,now):
    ig_token=os.environ['LCJ_INSTAGRAM_ACCESS_TOKEN']
    th_token=threads_token(state,now)
    ig=graph(IG+'?fields=id,username',ig_token)
    th=threads('me?fields=id,username',th_token)
    if ig.get('id')!=IG or ig.get('username')!=USERNAME or th.get('username')!=USERNAME:
        raise RuntimeError('Account mismatch; no publication permitted')
    state['checked_at']=now.isoformat()
    state['accounts']={'instagram':ig['id'],'threads':th['id'],'username':USERNAME}
    persist(state)
    return ig_token,th_token,th['id']

def due(now): return 14<=now.astimezone(JST).hour<24

def media(state):
    pack=load(BASE/'photo-library.json',[])
    for item in pack:
        if not valid_photo_license(item):
            raise RuntimeError('Missing licensed source')
        path=BASE/'media'/item['file']
        if path.name!=item['file'] or not path.is_file():
            raise RuntimeError('Reviewed photo missing: '+item['file'])
    return pack

def choose_photo(pack, journal, preferred_tags, planned=None):
    used_files={entry.get('photo') for entry in journal.values()}
    used_sources={entry.get('source', '').rstrip('/') for entry in journal.values()}
    used_sources.update(
        source.rstrip('/') for entry in journal.values()
        for source in entry.get('additional_sources', [])
    )
    def available(photo):
        sources=[photo['source'], *photo.get('additional_sources', [])]
        return scenic(photo) and photo['file'] not in used_files and not any(
            source.rstrip('/') in used_sources for source in sources
        )
    if planned and available(planned):
        return planned
    unused=[photo for photo in pack if available(photo)]
    if not unused:
        raise RuntimeError('Add reviewed photos before publishing; all are already used')
    return next((photo for tag in preferred_tags for photo in unused if photo['tag']==tag), unused[0])

def today_posts(platform,token,owner,day):
    if platform=='instagram':
        result=graph(owner+'/media?fields=id,caption,permalink,timestamp&limit=100',token)
    else:
        result=threads(owner+'/threads?fields=id,text,permalink,timestamp&limit=100',token)
    found=[]
    for post in result.get('data',[]):
        stamp=dt.datetime.fromisoformat(post['timestamp'].replace('Z','+00:00'))
        if stamp.astimezone(JST).date()==day: found.append(post)
    # If a page is full, fail closed rather than assert absence from a partial page.
    if len(result.get('data',[]))>=100 and not found:
        raise RuntimeError('Remote post history incomplete; inspect before publishing')
    return found

def fresh_topic(topics,journal,platform):
    entries=[e for k,e in journal.items() if k.endswith('/'+platform)]
    used={e.get('story') for e in entries}
    def norm(s): return re.sub(r'\W+','',s.casefold())
    past=[norm(e.get('text') or '') for e in entries]
    for item in topics:
        if item['id'] in used: continue
        if any(old.startswith(norm(item['short'])) for old in past): continue
        return item
    raise RuntimeError('Reviewed stories exhausted. Add new copy, never recycle.')

def caption(topic,platform,day):
    text=topic['short'] if platform=='threads' else topic['body']
    product=topic.get('product','-')
    if product=='-': return text
    if platform=='instagram':
        return text+'\n\n'+topic['cta']+' · See the guide in our profile.\n#JapanTravel #FirstTripToJapan'
    url=FREE.rsplit('/',1)[0]+'/'+product+'?'+urlencode(dict(
        utm_source='threads',utm_medium='social',utm_campaign='trip'+day.strftime('%y%m%d')))
    value=text+'\n\n'+topic['cta']+'\n'+url
    if len(value)>500: raise ValueError('Threads caption too long')
    return value

def scenic(item):
    return not re.search(r'manhole|parking|bicycle|container|nyumetsuzu|gurilandribs|drain cover|trash|signpost|駐輪|駐車|マンホール',item.get('title',''),re.I)

def publish_one(platform,token,owner,state,now,topics,pack):
    day=now.astimezone(JST).date(); key=day.isoformat()+'/'+platform
    entry=state.setdefault('journal',{}).get(key)
    if entry and entry.get('status')=='sent':
        # A lost permalink lookup is safe to resume; never re-create the post.
        if entry.get('id') and not entry.get('url'):
            fetch=graph if platform=='instagram' else threads
            entry['url']=fetch(entry['id']+'?fields=id,permalink',token).get('permalink')
            persist(state)
        return
    if entry and entry.get('status')=='observed_external': return
    observed=today_posts(platform,token,owner,day)
    if observed:
        state['journal'][key]={**(entry or {}),'status':'observed_external','ids':[p['id'] for p in observed],
            'urls':[p.get('permalink') for p in observed],'checked_at':now.isoformat()}
        persist(state);return
    if entry and entry.get('status') in ('preparing','publishing','unknown'):
        raise RuntimeError('Uncertain previous mutation for '+key+'; no resend')
    if entry is None:
        topic=fresh_topic(topics,state['journal'],platform)
        planned_media=None
        planned=load(BASE/'growth-plan.json',{}).get(day.isoformat(),{}).get(platform)
        if planned:
            planned_media=planned['media']
            if (Path(planned_media['file']).name!=planned_media['file'] or not planned_media.get('source')
                or planned_media.get('license')!='https://unsplash.com/license'
                or not planned_media.get('commercial_use') or not planned_media.get('modification_allowed')):
                raise RuntimeError('Unverified planned media')
        photo=choose_photo(pack,state['journal'],(topic['tag'],'garden','coast','rural','winter'),planned_media)
        video=photo['file'].endswith('.mp4')
        if video and platform!='instagram': raise RuntimeError('Video plan is Instagram only')
        ref='main'
        if photo.get('provider')=='wikimedia-commons' and os.environ.get('GITHUB_ACTIONS')=='true':
            ref=subprocess.check_output(['git','rev-parse','HEAD'],cwd=ROOT,text=True).strip()
        url=f'https://raw.githubusercontent.com/{REPO}/{ref}/social/lcj/media/'+photo['file']
        def check_public_media():
            with urlopen(url,timeout=20) as response:
                if response.status!=200 or not response.headers.get('Content-Type','').startswith('video/' if video else 'image/'):
                    raise RuntimeError('Public media unavailable')
        retry_read(check_public_media)
        text=caption_with_photo(topic,platform,day,photo)
        entry={'status':'preparing','story':topic['id'],'product':topic['product'],'text':text,'photo':photo['file'],'source':photo['source'],
               'started_at':now.isoformat()}
        if photo.get('provider')=='wikimedia-commons':
            entry.update(sha1=photo['sha1'],author=photo['author'],license=photo['license'],license_name=photo['license_name'])
        if photo.get('additional_sources'):
            entry['additional_sources']=photo['additional_sources']
        state['journal'][key]=entry;persist(state)
        try:
            if platform=='instagram':
                payload={'video_url':url,'media_type':'REELS','share_to_feed':'true','caption':text} if video else {'image_url':url,'caption':text}
                created=graph(owner+'/media',token,payload)
            else: created=threads(owner+'/threads',token,{'media_type':'IMAGE','image_url':url,'text':text})
        except Exception:
            entry['status']='unknown';persist(state);raise
        entry.update(status='ready',container=created['id']);persist(state)
    container=entry['container']
    if platform=='instagram': status=graph(container+'?fields=status_code',token).get('status_code')
    else: status=threads(container+'?fields=status',token).get('status')
    if status=='IN_PROGRESS': print(platform+' media processing; later run will check');return
    if status!='FINISHED': raise RuntimeError(platform+' container not publishable: '+str(status))
    entry['status']='publishing';persist(state)
    try:
        if platform=='instagram': result=graph(owner+'/media_publish',token,{'creation_id':container})
        else: result=threads(owner+'/threads_publish',token,{'creation_id':container})
    except Exception:
        entry['status']='unknown';persist(state);raise
    entry.update(status='sent',id=result['id'],sent_at=now.isoformat());persist(state)
    if platform=='instagram': detail=graph(result['id']+'?fields=id,permalink',token)
    else: detail=threads(result['id']+'?fields=id,permalink',token)
    entry['url']=detail.get('permalink');persist(state)
    print(platform+' published: '+str(entry['url']))

def capture_insights(state,token,now,refresh=False):
    # Only encrypted aggregate counters enter the public journal. No post bodies or IDs.
    day=now.astimezone(JST).date().isoformat()
    reports=state.setdefault('traffic_reports',{})
    if not refresh and reports.get(day,{}).get('format')==4:return
    previous=reports.get(day)
    try:
        from cryptography.hazmat.primitives import hashes,serialization
        from cryptography.hazmat.primitives.asymmetric import padding
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        public=serialization.load_der_public_key(base64.b64decode('MIIBojANBgkqhkiG9w0BAQEFAAOCAY8AMIIBigKCAYEAwS0DsbubRP6KXQkSmNIooFNUPnAWp7su324ItrGtiifO2uBC2tkZBSo8L1JvuoX2xfPLpk1lfM3/mcCArX7T4zDv5M31yaV3EC9DHSmR8g/GZgKZn9rKaocXUtCAB/SkqNLfex0e0D4xdo6KGzkcV0DkczvKimGyDHkxcWaRIWaLsVT30pOCtEEyZ4lJ31N3yqZUHaeCJj9IH0YbVNWy2kw9PwFZCeDgZcsDV4iqM4cPYJtiraWPFJJUGVrjb53tKwhoKRlnCjjowAuS9UtStlqUhBqmg+EIEUnHIJhX6vSPGn5Aw9DbeohWqDR0Sfyx7jdA2kZeGe/6em96Cwah7/9Y4A4Tqk6m8vOUjDsi6elDuvEj+YPzkcmeHk8MmUWf+RH5KfSiHi0kHxocXDRI3uBEK8hf24DEY5PRLghihDfheHWDssW5cZEG8iBUNmoTSXlt+EXJ2RpFhbMpJWQowYIWFDF4tGP441v8HsC4wD2fc2TdS9PzvMYZVRun5BSZAgMBAAE='))
        end=int(now.timestamp())
        data=threads('me/threads_insights?metric=clicks,views&since='+str(end-30*86400)+'&until='+str(end),token)
        result={}
        for row in data.get('data',[]):
            metric=row.get('name')
            if metric not in ('clicks','views'):continue
            result[metric]={k:row[k] for k in ('period','values','total_value','value','description','breakdowns','total','data','link_total_values') if k in row}
            result[metric]['fields']=sorted(row.keys())
        def valid(v):
            return type(v) is int or (isinstance(v,str) and v.isdecimal())
        clicks=result.get('clicks',{})
        total=clicks.get('total_value')
        complete=valid(clicks.get('value')) or valid(total.get('value') if isinstance(total,dict) else total) or any(valid(v.get('value')) for v in (clicks.get('values') or []))
        links=clicks.get('link_total_values')
        if isinstance(links,list) and links:
            complete=complete or all(isinstance(x,dict) and valid(x.get('value')) for x in links)
        if not complete:print('::warning::Missing click count; no zero inferred')
        key=AESGCM.generate_key(bit_length=256)
        nonce=os.urandom(12)
        wrapped=public.encrypt(key,padding.OAEP(mgf=padding.MGF1(hashes.SHA256()),algorithm=hashes.SHA256(),label=None))
        body=AESGCM(key).encrypt(nonce,json.dumps(result).encode(),day.encode())
        reports[day]={'status':'ok' if complete else 'partial','format':4,'at':now.isoformat(),'sealed':base64.b64encode(wrapped+nonce+body).decode()}
    except Exception as error:
        status=str(error).split(';')[0] if re.fullmatch(r'Meta API HTTP [0-9]+; inspect before any retry',str(error)) else 'unavailable'
        reports[day]={'status':status,'format':4,'at':now.isoformat(),'kind':type(error).__name__}
        print('::warning::Threads account insights unavailable. Do not interpret missing clicks as zero.')
    if previous and previous.get('status')=='ok' and reports[day]['status']!='ok':
        reports[day]=previous
    for old in sorted(reports)[:-45]:del reports[old]
    persist(state)

def main(operation):
    now=dt.datetime.now(dt.timezone.utc)
    state=load(STATE,{'journal':{}})
    tokens=accounts(state,now)
    if operation in ("publish","monitor"):capture_insights(state,tokens[1],now,refresh=operation=="monitor")
    pack=media(state)
    topics=load(BASE/'trip-stories.json',[])
    if len(topics)<14: raise RuntimeError('Insufficient reviewed topic library')
    for topic in topics:
        for platform in ('instagram','threads'): caption(topic,platform,now.astimezone(JST).date())
    if operation=='diagnose':
        for platform,token,owner in [('instagram',tokens[0],IG),('threads',tokens[1],tokens[2])]:
            posts=today_posts(platform,token,owner,now.astimezone(JST).date())
            print(platform+' account verified; today posts='+str(len(posts)))
        print('LCJ connection/content checks passed. No posts created.');return
    if operation=='monitor':
        print('Account checks passed; monitor only.');return
    config=load(BASE/'config.json',{})
    if not config.get('enabled'):
        print('Publishing disabled.');return
    # Pre-stock before the daily publishing window, as well as during it.
    # Preparation never creates posts outside the configured window.
    pack=replenish_photos(pack,state,now)
    available=len(unused_photos(pack,state['journal']))
    if available<PHOTO_LOW:
        print(f'::warning::LCJ photo stock low ({available}); next scheduled run will replenish.')
    if not due(now):
        print('Outside same-day 14:00-23:59 JST window; photo preparation only.');return
    errors=[]
    for platform,token,owner in [('instagram',tokens[0],IG),('threads',tokens[1],tokens[2])]:
        try: publish_one(platform,token,owner,state,now,topics,pack)
        except Exception as error: errors.append(platform+': '+str(error))
    if errors: raise RuntimeError('; '.join(errors))

if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('operation',choices=['diagnose','publish','monitor'])
    try: main(parser.parse_args().operation)
    except Exception as error:
        print(type(error).__name__+': '+str(error));raise SystemExit(1)
