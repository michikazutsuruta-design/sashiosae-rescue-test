"""PC-independent content build, Buffer scheduling and publication monitoring.

Default disabled. No secrets in files. Unknown mutation outcomes are never retried.
"""
from __future__ import annotations
import argparse, datetime as dt, hashlib, json, os, re, subprocess, time
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from difflib import SequenceMatcher

ROOT = Path(__file__).resolve().parents[1]
JST = dt.timezone(dt.timedelta(hours=9))
STATE = ROOT / 'social/state.json'
CONFIG = ROOT / 'social/config.json'
FOOTER = ('初回相談無料。プロフィールの公式サイトへ。フォームは24時間受付、担当者確認後に返信します。'
          '\n※相談だけで差押え・競売の手続は停止しません。期限や法的判断は通知元・専門家へ確認してください。'
          '\n個人番号・口座情報はコメントやDMに送らないでください。'
          '\n運営：株式会社ライドエステート\n#差押えレスキュー #不動産相談'
          '\nhttps://tinyurl.com/SASHIOSAERESCUE')

def load(path, default):
    return json.loads(path.read_text(encoding='utf-8')) if path.exists() else default

def write_state(state):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix('.tmp')
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding='utf-8')
    tmp.replace(STATE)

def persist(state):
    """Persist journal remotely BEFORE creating a post; serial workflow prevents races."""
    write_state(state)
    subprocess.run(['git', 'add', 'social/state.json', 'social/content', 'social/media'], cwd=ROOT, check=True)
    changed = subprocess.run(['git', 'diff', '--cached', '--quiet'], cwd=ROOT)
    if changed.returncode == 1:
        subprocess.run(['git', 'commit', '-m', 'Update social publishing journal and media'], cwd=ROOT, check=True)
        subprocess.run(['git', 'pull', '--rebase', 'origin', 'main'], cwd=ROOT, check=True)
        subprocess.run(['git', 'push', 'origin', 'HEAD'], cwd=ROOT, check=True)
    elif changed.returncode != 0:
        raise RuntimeError('Cannot inspect journal changes')

class RequestStatusError(RuntimeError):
    def __init__(self, status, retry_after):
        super().__init__(f'HTTP {status}; Retry-After={retry_after}')
        self.status = status


def request_json(url, payload, token):
    req = Request(url, json.dumps(payload).encode(), {'Authorization': 'Bearer '+token,
                  'Content-Type': 'application/json'}, method='POST')
    try:
        with urlopen(req, timeout=90) as response:
            return json.load(response)
    except HTTPError as error:
        # Do not log bodies/tokens, and do not retry 429 or uncertain mutations.
        raise RequestStatusError(error.code, error.headers.get('Retry-After', 'unknown')) from None

def graphql(query, variables):
    body = request_json('https://api.buffer.com', {'query': query, 'variables': variables}, os.environ['BUFFER_API_KEY'])
    if body.get('errors'):
        raise RuntimeError('Buffer GraphQL request failed; check scopes/schema in a read-only diagnostic')
    return body['data']

CHANNEL = '''query Channel($input: ChannelInput!) {
 channel(input:$input) {id name service externalLink organizationId isDisconnected isQueuePaused isLocked}
}'''
POSTS = '''query Posts($input: PostsInput!, $after: String) {
 posts(input:$input, first:100, after:$after) {
 edges {node {id channelId text dueAt status externalLink metadata { ... on InstagramPostMetadata {type} }}}
 pageInfo {hasNextPage endCursor}
 }}'''
CREATE = '''mutation Create($input: CreatePostInput!) {
 createPost(input:$input) {
 ... on PostActionSuccess {post {id channelId dueAt status text externalLink}}
 ... on MutationError {message}
 }}'''

def channels(config):
    result = {}
    for service in ('instagram', 'threads'):
        channel = graphql(CHANNEL, {'input': {'id': config[service]}})['channel']
        if channel['name'].lstrip('@') != config['handle'] or channel['service'] != service:
            raise RuntimeError('Wrong posting account: stopped')
        if any(channel[k] for k in ('isDisconnected', 'isLocked', 'isQueuePaused')):
            raise RuntimeError('Channel requires attention: '+service)
        result[service] = channel
    return result

def fetch_posts(channel_map, now):
    organizations = {c['organizationId'] for c in channel_map.values()}
    if len(organizations) != 1:
        raise RuntimeError('Unexpected organizations')
    args = {'organizationId': next(iter(organizations)), 'filter': {
        'channelIds': [c['id'] for c in channel_map.values()],
        'status': ['scheduled','sending','sent','error','draft']}}
    result, after = [], None
    for _ in range(10):
        page = graphql(POSTS, {'input': args, 'after': after})['posts']
        result.extend(e['node'] for e in (page['edges'] or []))
        if not page['pageInfo']['hasNextPage']:
            return result
        after = page['pageInfo']['endCursor']
    raise RuntimeError('Too many posts to reconcile safely')

def normalized_site_links(text):
    # Public destinations approved by the owner; do not modify other links.
    return re.sub(r'https://www\.remaxride-tsuruta\.com(?:/en)?/?',
                  'https://tinyurl.com/RIDEESTATE',text).replace(
        'https://michikazutsuruta-design.github.io/sashiosae-rescue-test/',
        'https://tinyurl.com/SASHIOSAERESCUE')

def refresh_scheduled_links(posts,state,save,channel_ids,now):
    entries={v.get('id'):v for v in state['journal'].values() if v.get('id')}
    for post in posts:
        if post['channelId'] not in channel_ids or post['id'] not in entries: continue
        entry=entries[post['id']]
        if entry.get('link_update')=='attempting':
            approved=('https://tinyurl.com/RIDEESTATE' if post['channelId']=='6ae6e299e29c69a1712300e4' else 'https://tinyurl.com/SASHIOSAERESCUE')
            if post['status']=='scheduled' and approved in post['text'] and normalized_site_links(post['text'])==post['text']:
                entry['link_update']='complete'
                if 'caption' in entry:entry['caption']=post['text']
                save(state)
            else:
                raise RuntimeError('Uncertain link update requires reconciliation: '+post['id'])
        if post['status']!='scheduled': continue
        stamp=parsed(post.get('dueAt'))
        if not stamp or stamp<=now+dt.timedelta(minutes=10): continue
        text=normalized_site_links(post['text'])
        if text==post['text']:
            if 'caption' in entry and entry['caption']!=text:
                entry['caption']=text;save(state)
            continue
        entry['link_update']='attempting';save(state)
        query='''mutation Edit($input: EditPostInput!) { editPost(input:$input) {
          ... on PostActionSuccess { post { id channelId dueAt status text externalLink } }
          ... on MutationError { message } } }'''
        result=graphql(query,{'input':{'id':post['id'],'text':text}})['editPost']
        updated=result.get('post')
        if not updated or updated['id']!=post['id'] or updated['channelId']!=post['channelId'] or parsed(updated['dueAt'])!=stamp or updated['text']!=text:
            raise RuntimeError('Link edit outcome requires reconciliation: '+post['id'])
        post.update(updated)
        if 'caption' in entry:entry['caption']=text
        entry['link_update']='complete';save(state)
        print('Updated scheduled website link; post identity and time preserved.')

def due(date, hour):
    return dt.datetime.combine(date, dt.time(hour), JST).astimezone(dt.timezone.utc)

def target_slots(now, horizon=3):
    slots = []
    for offset in range(1, horizon+1):
        day = now.astimezone(JST).date()+dt.timedelta(days=offset)
        slots.extend((day, 'post', service, due(day,21)) for service in ('instagram','threads'))
        if day.weekday() in (0,2,4):
            slots.append((day, 'reel', 'instagram', due(day,15)))
    return sorted(slots, key=lambda x:x[3])

def parsed(value):
    return dt.datetime.fromisoformat(value.replace('Z','+00:00')) if value else None

def same_slot(post, channel_id, timestamp):
    return (post['channelId']==channel_id and post.get('status')!='draft' and post.get('dueAt')
            and abs((parsed(post['dueAt'])-timestamp).total_seconds())<60)

def validate(content, history):
    if not isinstance(content, dict) or set(content) != {'title','body','slides'}:
        raise ValueError('Unexpected content structure')
    if not isinstance(content['title'],str) or not 2<=len(content['title'])<=18:
        raise ValueError('Title length')
    if not isinstance(content['body'],str) or not 30<=len(content['body'])<=170:
        raise ValueError('Body length')
    if not isinstance(content['slides'],list) or len(content['slides'])!=4:
        raise ValueError('Four slides required')
    if any(not isinstance(s,str) or not 2<=len(s)<=42 for s in content['slides']):
        raise ValueError('Slide length')
    text = content['title']+content['body']+''.join(content['slides'])
    # These posts are limited to organization/preparation, not legal/financial advice.
    if re.search(r'鶴田|[0-9０-９]|https?://|@|必ず|絶対|保証|借金.{0,5}(なく|消)|停止でき|高利回り|実績|口コミ|成功率|万円|利率|条文|法律では|裁判所は|債権者は|してください.{0,3}(口座|個人番号)',text):
        raise ValueError('Unapproved claim or sensitive-data instruction')
    if any(SequenceMatcher(None,content['body'],old).ratio()>.80 for old in history):
        raise ValueError('Content too similar to recent posts')
    return content

def _generate_once(config, day, kind, history):
    topic = config['topics'][(day.toordinal()+(3 if kind=='reel' else 0))%len(config['topics'])]
    instruction = ('日本語の不動産相談窓口の短い投稿を作成。対象テーマの相談準備・情報整理だけを扱う。'
        '法律・制度・期限・費用・結果・金融判断を説明しない。恐怖訴求、架空事例、個人名、数値、URL、ハッシュタグは禁止。'
        '相談の効果や停止を約束しない。個人番号や口座情報、画像などの送信を求めない。'
        '本文は三十〜百七十文字、見出しは十八文字以下で、相談者に語りかける短く自然な言葉にする。冒頭は検索する本人の言葉で、封筒を開けた瞬間や次回の引落しが難しいと分かった瞬間など、一つの場面を問いにする。例：裁判所から封筒が届いたら？、次の引落しに足りない？。本文とスライドはその場面で確認する具体的な手がかりを変える。スライド四枚は各四十二文字以下。'
        'JSONのみ返す: {"title":"短い見出し","body":"本文","slides":["一枚目","二枚目","三枚目","四枚目"]}。'
        '最後のスライドはプロフィールの公式サイトへの案内。フッターやCTAはプログラムが付ける。/no_think')
    url = f'https://api.cloudflare.com/client/v4/accounts/{os.environ["CLOUDFLARE_ACCOUNT_ID"]}/ai/run/{config["model"]}'
    schema={'type':'object','additionalProperties':False,'properties':{
        'title':{'type':'string','minLength':2,'maxLength':18},
        'body':{'type':'string','minLength':30,'maxLength':170},
        'slides':{'type':'array','minItems':4,'maxItems':4,'items':{'type':'string','minLength':2,'maxLength':42}}},
        'required':['title','body','slides']}
    raw = request_json(url, {'messages':[{'role':'system','content':instruction},
        {'role':'user','content':json.dumps({'theme':topic,'format':kind,'avoid':history[-12:]},ensure_ascii=False)}],
        'max_tokens':1800,'temperature':0.65,'response_format':{'type':'json_schema','json_schema':schema}}, os.environ['CLOUDFLARE_API_TOKEN'])
    if not raw.get('success',False):
        raise RuntimeError('AI generation failed; no paid fallback')
    result = raw['result']
    text = result.get('response') or result.get('choices',[{}])[0].get('message',{}).get('content','')
    if isinstance(text,dict):
        return validate(text,history)
    text = re.sub(r'<think>.*?</think>','',text,flags=re.S).strip()
    text = re.sub(r'^```(?:json)?\s*|\s*```$','',text).strip()
    return validate(json.loads(text),history)


# Prewritten preparation-only copy goes through exactly the same checks as AI copy.
SAFE_DRAFTS = (
    ('裁判所から封筒が届いたら？', '封筒を開けたら、書類の表題と差出人を確認。全ページを手元にそろえ、記載された連絡先や回答日の欄に目印を付けておくと、問い合わせの際に見返せます。', '書類の表題と差出人を見る', '回答日と連絡先の欄を探す'),
    ('次の引落しに足りない？', '住宅ローンの次の引落しが難しそうなら、返済予定表と毎月の収入・固定費を手元に。借入先へ相談する際、いつから支払いが難しくなりそうかを伝えやすくなります。', '返済予定表を手元に置く', '収入と固定費を書き出す'),
    ('銀行と裁判所の封筒がある？', '書類が重なっていると、どこから何が届いたか混ざりやすくなります。差出人ごとに書類を分け、手元で到着順に並べると、経緯を話しやすくなります。', '差出人ごとに分ける', '届いた順に書類を並べる'),
    ('着信の相手が分からない？', '住宅ローンに関する留守電が入ったら、名乗った部署と着信日時を手元に控えましょう。折り返し先は、契約書や借入先の公式サイトでも確認できます。', '留守電の部署名と日時を控える', '借入先の公式連絡先と照合する'),
    ('家族にまだ言えていない？', '話し始めるのが難しいときは、届いた書類の表題と、今いちばん一緒に確認したいことを紙に書いておくと、どこから話すか決めやすくなります。', '書類の表題を控える', '一緒に確認したいことを決める'),
    ('返済の相談で何を話す？', '電話で説明に迷いそうなら、支払いが難しくなったきっかけと、今後見込める収入の変化を別々にメモ。思い出せる範囲から準備できます。', '支払いが難しくなったきっかけを書く', 'これからの収入の見通しを添える'),
    ('空き家の書類、どこにある？', '実家の空き家を相談するなら、手元にある固定資産税の通知や建物の資料から探してみましょう。見つかった資料の名前だけでも、最初に伝える内容を整理できます。', '固定資産税の通知を探す', '建物の資料をまとめる'),
    ('聞いた内容を忘れそう？', '相談の電話を切る前に、次に自分がすることを相手に確認しておきましょう。手元に担当部署と案内された持ち物を書いておくと、次の連絡で見返せます。', '次に自分がすることを聞き直す', '担当部署と持ち物を控える'),
)

def generate(config, day, kind, history):
    for _ in range(2):
        try:
            return _generate_once(config, day, kind, history)
        except RequestStatusError as error:
            if error.status not in (404, 410):
                raise
            print('Generation endpoint unavailable; using reviewed copy.')
            history = history[-(len(SAFE_DRAFTS) - 1):]
            break
        except (ValueError, TypeError, KeyError):
            print('Draft did not pass checks; trying another safe draft.')
    start = (day.toordinal() + (3 if kind == 'reel' else 0)) % len(SAFE_DRAFTS)
    for offset in range(len(SAFE_DRAFTS)):
        title, body, first_step, second_step = SAFE_DRAFTS[(start + offset) % len(SAFE_DRAFTS)]
        draft = {'title': title, 'body': body,
                 'slides': [title, first_step, second_step, 'プロフィールの公式サイトへ']}
        try:
            checked = validate(draft, history)
        except ValueError:
            continue
        print('Using validated preparation-only fallback copy.')
        return checked
    raise ValueError('No distinct validated copy available; no post scheduled')

def wrapped(text, limit):
    return '\n'.join(text[i:i+limit] for i in range(0,len(text),limit))

VISUAL_VERSION = 'scene-first-v7'

def render_card(content, target, index, *, panel='feed'):
    from PIL import Image, ImageDraw, ImageFont

    font_path = Path('/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc')
    if os.name == 'nt':
        font_path = Path(os.environ['WINDIR']) / 'Fonts/meiryo.ttc'
    label_font = ImageFont.truetype(str(font_path), 32)
    title_font = ImageFont.truetype(str(font_path), 84)
    body_font = ImageFont.truetype(str(font_path), 44)
    background, ink, accent, label = (
        ('#F5E9D9', '#292623', '#9A482C', '相談の前に'),
        ('#132F3C', '#F5F5ED', '#9BD5C9', '住まいの相談メモ'),
        ('#E4EBE0', '#22332A', '#496C59', '話すことを整理する'),
    )[index]
    image = Image.new('RGB', (1080, 1350), background)
    draw = ImageDraw.Draw(image)
    draw.text((96, 92), label, fill=accent, font=label_font)
    heading = wrapped(content['title'], 10)
    if index == 0:
        draw.rounded_rectangle((56, 165, 1024, 505), radius=32, fill='#FFFFFF')
    elif index == 1:
        draw.rectangle((0, 0, 24, 1350), fill=accent)
    else:
        draw.rectangle((56, 165, 1024, 505), outline=accent, width=4)
    draw.multiline_text((96, 220), heading, fill=ink, font=title_font, spacing=22)
    draw.line((96, 526, 984, 526), fill=accent, width=4)
    if panel == 'hook':
        draw.multiline_text((96, 607), wrapped(content['slides'][1], 20), fill=ink, font=body_font, spacing=16)
    elif index == 0 and panel == 'feed':
        draw.multiline_text((96, 607), wrapped(content['body'], 20), fill=ink, font=body_font, spacing=16)
    else:
        for row, slide in enumerate(content['slides'][1:3]):
            y = 605 + row * 250
            if index == 1:
                draw.rounded_rectangle((96, y + 13, 126, y + 43), radius=5, outline=accent, width=3)
            else:
                draw.ellipse((100, y + 20, 120, y + 40), fill=accent)
            draw.multiline_text((156, y), wrapped(slide, 18), fill=ink, font=body_font, spacing=14)
    draw.line((96, 1159, 984, 1159), fill=accent, width=4)
    draw.text((96, 1201), '差押えレスキュー  ／  公式サイトはプロフィールへ', fill=ink, font=label_font)
    image.save(target)

def render(content, folder, kind, day=None):
    """Show the day's hook on feed cards and lead reels with the hook."""
    import shutil
    sources=[ROOT/'social/assets'/name for name in (
        'rescue-notice-v5.png','rescue-family-v5.png','rescue-home-v5.png')]
    if not all(p.exists() for p in sources):
        raise RuntimeError('Reviewed photographic creative missing; no illustration fallback')
    folder.mkdir(parents=True,exist_ok=True)
    text=content['title']+content.get('body','')
    if any(word in text for word in ('空き家','相続')): selected=2
    elif any(word in text for word in ('家族','希望','暮らし')): selected=1
    else: selected=0
    if kind=='post':
        target=folder/'0.png'
        if day is None:
            shutil.copyfile(sources[selected], target)
        else:
            render_card(content, target, day.toordinal() % 3)
        return target
    cover = folder / 'hook.png'
    steps = folder / 'steps.png'
    style = day.toordinal() % 3 if day else selected
    render_card(content, cover, style, panel='hook')
    render_card(content, steps, (style + 1) % 3, panel='steps')
    ordered = [cover, sources[selected], steps]
    command=['ffmpeg','-hide_banner','-loglevel','error','-y']
    for p in ordered:command+=['-loop','1','-t','5','-i',str(p)]
    command+=['-f','lavfi','-i','anullsrc=channel_layout=stereo:sample_rate=48000']
    filters=[]
    for i in range(3):
        filters.append(f'[{i}:v]scale=1080:1920:force_original_aspect_ratio=decrease,pad=1080:1920:(ow-iw)/2:(oh-ih)/2:color=0x0a1b2d,setsar=1,fps=30,format=yuv420p,settb=AVTB[v{i}]')
    filters+=['[v0][v1]xfade=transition=fade:duration=0.6:offset=4.4[x1]',
              '[x1][v2]xfade=transition=fade:duration=0.6:offset=8.8[out]']
    output=folder/'reel.mp4'
    command+=['-filter_complex',';'.join(filters),'-map','[out]','-map','3:a','-t','13.8',
              '-c:v','libx264','-preset','fast','-crf','23','-pix_fmt','yuv420p','-c:a','aac','-movflags','+faststart',str(output)]
    subprocess.run(command,check=True)
    return output

def checkpoint_media(state,config,path):
    persist(state)
    commit=subprocess.check_output(['git','rev-parse','HEAD'],cwd=ROOT,text=True).strip()
    url=f'https://raw.githubusercontent.com/{config["repository"]}/{commit}/{path.relative_to(ROOT).as_posix()}'
    # Fetch the public asset using the same URL Buffer will consume. Do not schedule until available.
    for attempt in range(6):
        try:
            with urlopen(Request(url,method='HEAD'),timeout=20) as r:
                if r.status==200: return url
        except HTTPError as e:
            if e.code!=404: raise
        time.sleep(5)
    raise RuntimeError('Media not publicly available yet; stopped before scheduling')

def is_nonblocking_historical_error(post, state, config, now):
    """Retain explicitly reviewed old errors without failing new monitoring runs.

    This does not mark the post sent or retry it. Unlisted errors and mismatched
    identities/slots remain actionable failures.
    """
    if post.get('status') != 'error' or post.get('externalLink'):
        return False
    for key, post_id in config.get('nonblocking_historical_errors', {}).items():
        if post.get('id') != post_id:
            continue
        entry = state['journal'].get(key, {})
        service = key.rsplit('/', 1)[-1]
        stamp = parsed(post.get('dueAt'))
        if (entry.get('id') == post_id and entry.get('status') == 'error'
                and not entry.get('url') and post.get('channelId') == config.get(service)
                and stamp and stamp == parsed(entry.get('dueAt'))
                and stamp < now - dt.timedelta(days=7)):
            return True
    return False


def run(monitor_only=False):
    config=load(CONFIG,{})
    if not config.get('enabled'):
        raise RuntimeError('Not activated: live connection approval and smoke test required')
    if not config.get('cloudflare_free_plan_confirmed'):
        raise RuntimeError('Cloudflare Free plan confirmation required; no paid fallback')
    now=dt.datetime.now(dt.timezone.utc)
    state=load(STATE,{'journal':{},'history':[]})
    for folder in ('content','media'): (ROOT/'social'/folder).mkdir(exist_ok=True)
    channel_map=channels(config)
    posts=fetch_posts(channel_map,now)
    refresh_scheduled_links(posts,state,persist,{c['id'] for c in channel_map.values()},now)
    # Refresh past reservations as well as upcoming slots during monitor-only runs.
    remote_by_id={p['id']:p for p in posts}
    for entry in state['journal'].values():
        remote=remote_by_id.get(entry.get('id'))
        if remote:
            entry.update(status=remote['status'],url=remote.get('externalLink'))
    problems=[]
    for post in posts:
        if post['status']=='error':
            if is_nonblocking_historical_error(post, state, config, now):
                print(f'WARNING: historical Buffer publishing error remains recorded (no replay): {post["id"]}')
            else:
                problems.append(f'Buffer publishing error: {post["id"]}')
        if post.get('dueAt') and parsed(post['dueAt'])<now-dt.timedelta(minutes=45):
            if post['status'] in ('scheduled','sending'): problems.append(f'Publication overdue: {post["id"]}')
            if post['status']=='sent' and not post.get('externalLink'): problems.append(f'Public URL missing: {post["id"]}')
    counts={s:sum(p['channelId']==c['id'] and p['status'] in ('scheduled','sending') for p in posts) for s,c in channel_map.items()}
    generated=0
    if not monitor_only:
        for day,kind,service,timestamp in target_slots(now,config['lookahead_days']):
            key=f'{day}/{kind}/{service}'
            found=[p for p in posts if same_slot(p,config[service],timestamp)]
            if found:
                if len(found)>1: problems.append('Multiple posts at '+key)
                state['journal'][key]={**state['journal'].get(key,{}),'status':found[0]['status'],'id':found[0]['id'],'dueAt':timestamp.isoformat(),'url':found[0].get('externalLink')}
                continue
            previous=state['journal'].get(key)
            if previous:
                # Attempt was journaled before mutation. API may have accepted it despite a timeout.
                problems.append('Unresolved prior attempt; manual check required: '+key)
                continue
            if counts[service]>=config['queue_limit']:
                problems.append('Queue full: '+service); continue
            content_path=ROOT/'social/content'/f'{day}-{kind}.json'
            if content_path.exists():
                content=load(content_path,{})
            else:
                if generated>=2: continue  # Per-run hard limit; no infinite AI retries.
                content=generate(config,day,kind,state['history'])
                generated+=1
                content_path.write_text(json.dumps(content,ensure_ascii=False,indent=2),encoding='utf-8')
                state['history']=(state['history']+[content['body']])[-180:]
            folder=ROOT/'social/media'/f'{day}-{kind}'
            media=render(content,folder,kind,day)
            media_url=checkpoint_media(state,config,media)
            payload={'text':content['title']+'\n\n'+content['body']+'\n\n'+FOOTER,'channelId':config[service],
                'assets':[{('video' if kind=='reel' else 'image'):{'url':media_url}}],
                'schedulingType':'automatic','mode':'customScheduled','dueAt':timestamp.isoformat(),
                'needsApproval':False,'aiAssisted':True}
            if service=='instagram': payload['metadata']={'instagram':{'type':kind,'shouldShareToFeed':True,'isAiGenerated':True}}
            state['journal'][key]={'status':'attempting','dueAt':timestamp.isoformat()}
            persist(state)
            try:
                result=graphql(CREATE,{'input':payload})['createPost']
                if not result.get('post'): raise RuntimeError('Buffer rejected scheduling; inspect channel limits/scopes')
                post=result['post']; state['journal'][key]={'status':post['status'],'id':post['id'],'dueAt':post['dueAt'],'url':post.get('externalLink')}
                posts.append(post); counts[service]+=1
                persist(state)
            except Exception:
                # The remote 'attempting' record survives interruption; no blind reposting.
                problems.append('Scheduling outcome needs reconciliation: '+key)
                break
    state['last_check']=now.isoformat(); persist(state)
    if problems: raise RuntimeError('; '.join(problems))
    print('Publication status checked; missing upcoming slots processed.')

def diagnose():
    """Read-only Buffer check and one bounded AI generation; never schedule."""
    config=load(CONFIG,{})
    if not config.get('cloudflare_free_plan_confirmed'):
        raise RuntimeError('Free plan not confirmed')
    channel_map=channels(config)
    posts=fetch_posts(channel_map,dt.datetime.now(dt.timezone.utc))
    print('Verified channels:', ', '.join(channel_map))
    print('Remote post counts:', {s:sum(p['channelId']==c['id'] for p in posts) for s,c in channel_map.items()})
    content=generate(config,dt.datetime.now(JST).date()+dt.timedelta(days=3),'post',[])
    print('AI content validation passed:',content['title'])
    folder=ROOT/'social/media/diagnostic'
    media=render(content,folder,'post')
    print('Image rendering passed:',media.name)

if __name__=='__main__':
    parser=argparse.ArgumentParser(); parser.add_argument('--monitor-only',action='store_true'); parser.add_argument('--diagnose',action='store_true')
    args=parser.parse_args()
    if args.diagnose: diagnose()
    else: run(args.monitor_only)
