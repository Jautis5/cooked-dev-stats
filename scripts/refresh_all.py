"""Unattended cloud collection with optional official reads. No local browser."""
import concurrent.futures, copy, datetime, json, os, pathlib, re, sys
import collect as base
import collect_channels as extra
from import_channel_capture import collection_run_key, grid_observed_in_run
from snapshot_merge import validate, timestamp
from publications import reconcile, publication_id
from inventory_health import inventory_health, preserve_verified_inventory
from public_fallbacks import refresh_fallbacks
import official_broker
ROOT = pathlib.Path(__file__).resolve().parents[1]


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix('.json.tmp')
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')
    temp.replace(path)


def metric_health(data, observed_at, run_key=None):
    def fresh(metric):
        return timestamp(metric.get('at')) >= timestamp(observed_at) or grid_observed_in_run(metric, run_key)
    out = {}
    for account in data['accounts']:
        objects = [account] + [v['posts'][account['id']] for v in data['videos'] if account['id'] in v['posts']]
        metrics = [m for obj in objects for m in obj.get('metrics', {}).values()]
        views = [obj.get('metrics', {}).get('views') for obj in objects[1:]]
        inventory = data.get('discovery', {}).get(account['id'], {})
        keys = {'views', 'likes', 'comments', 'shares'} | {k for obj in objects[1:] for k in obj.get('metrics', {})}
        coverage = {}
        for key in sorted(keys):
            known = [obj.get('metrics', {}).get(key) for obj in objects[1:]]
            known = [m for m in known if m and base.num(m.get('value')) is not None]
            coverage[key] = {'known': len(known), 'updated': sum(fresh(m) for m in known),
                             'missing': len(objects)-1-len(known),
                             'oldestAt': min((m['at'] for m in known), key=timestamp, default=None)}
        out[account['id']] = {
            'name': account['name'], 'status': account['status'],
            'metricsUpdated': sum(fresh(m) for m in metrics),
            'metricsKnown': len(metrics),
            'viewsUpdated': sum(fresh(obj.get('metrics', {}).get('views', {})) for obj in objects[1:]),
            'postsKnown': len(objects)-1,
            'viewsKnown': sum(bool(m) for m in views),
            'metricCoverage': coverage,
            'oldestViewAt': min((m['at'] for m in views if m), key=timestamp, default=None),
            'inventoryStatus': inventory.get('status', 'unverified'),
            'inventoryComplete': inventory.get('complete') is True,
            'inventoryCheckedAt': inventory.get('checkedAt'),
            'inventoryAudit': inventory_health(data, account, observed_at),
            'reportedPostCount': account.get('metrics', {}).get('publishedCount'),
            'latestMetricAt': max((m['at'] for m in metrics), key=timestamp, default=None),
            'access': 'inactive' if not base.is_active(account) else 'authorized_cloud' if inventory.get('method') == 'official_api' else 'authorization_required' if account['id'] in ['instagram','facebook'] and inventory.get('status') == 'session_required' else 'public_cloud',
        }
    return out


def include_facebook_public_counters(data, health, channel_id, observed_at):
    """Include the later, separate Facebook public measurement in this run's coverage."""
    account = next(a for a in data['accounts'] if a['id'] == 'facebook')
    if account['status'] == 'unavailable':
        account.update(status='partial', lastSuccessAt=observed_at,
                       message='Public video view counters refreshed; other metrics and inventory can require authorization.')
    channel_health = health.get('channels', {}).get(channel_id)
    if not channel_health or channel_health['status'] != 'completed':
        return
    facebook_health = metric_health(data, health['startedAt'], health.get('collectionRunKey'))['facebook']
    channel_health['platforms']['facebook'] = facebook_health
    channel_health['metricsUpdated'] = sum(p['metricsUpdated'] for p in channel_health['platforms'].values())
    data['cloudCollection']['metricsUpdated']['facebook'] = facebook_health['metricsUpdated']
    health['completedAt'] = max(health['completedAt'], observed_at, key=timestamp)


def prefetch_youtube(root, registry, read=None):
    """Read owned public watch counters before inventory and other-platform load.

    Every successful result keeps its actual observation time. Failed reads add
    nothing; the normal collector can still retry and retain prior observations.
    """
    jobs=[]
    for config in registry:
        path=(root/config['dataPath']).resolve()
        if not path.is_relative_to((root/'data').resolve()):raise ValueError('Unsafe channel data path')
        data=json.loads(path.read_text())
        account=next((a for a in data['accounts'] if a['id']=='youtube' and base.is_active(a)),None)
        if not account:continue
        owner=account.get('expectedChannelId') or account['url'].rstrip('/').split('/')[-1]
        if not re.fullmatch(r'UC[A-Za-z0-9_-]{22}',owner):continue
        for video in data['videos']:
            post=video['posts'].get('youtube')
            if not post or not re.fullmatch(r'[A-Za-z0-9_-]{11}',str(post.get('id',''))):continue
            try:
                if publication_id('youtube',post['url'],account)!=post['id']:continue
            except ValueError:continue
            jobs.append((config['id'],owner,{'id':post['id'],'url':post['url'],'metrics':{}}))
    def collect_one(job):
        channel,owner,post=job
        result,error=base.attempt(read or base.youtube_video,post,owner)
        return (channel,post['id']),result.get('metrics',{}) if result else {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        found=dict(pool.map(collect_one,jobs))
    print(json.dumps({'youtubePrefetch':{'attempted':len(jobs),'observed':sum(bool(m) for m in found.values())}}),flush=True)
    return found


def apply_youtube_prefetch(data, channel, found):
    for video in data['videos']:
        post=video['posts'].get('youtube')
        if not post:continue
        for key,metric in found.get((channel,post['id']),{}).items():
            if timestamp(metric.get('at'))>timestamp(post.get('metrics',{}).get(key,{}).get('at')):
                post.setdefault('metrics',{})[key]=copy.deepcopy(metric)
    return data


def refresh(root=ROOT):
    policy = json.loads((root / 'data/collection-policy.json').read_text())
    started = datetime.datetime.now(datetime.timezone.utc).isoformat()
    base.NOW = started
    run_url = None
    if os.environ.get('GITHUB_ACTIONS') == 'true':
        run_url = 'https://github.com/' + os.environ['GITHUB_REPOSITORY'] + '/actions/runs/' + os.environ['GITHUB_RUN_ID']
    health = {'version': 1, 'startedAt': started, 'provider': 'GitHub Actions' if run_url else 'local_verification', 'trigger': os.environ.get('GITHUB_EVENT_NAME', 'unknown') if run_url else 'local_verification', 'intervalMinutes': policy['intervalMinutes'], 'runUrl': run_url, 'channels': {}}
    run_key = collection_run_key() if run_url else None
    if run_key:
        health['collectionRunKey'] = run_key
    initiator = os.environ.get('COLLECTION_INITIATOR','unknown') if run_url else 'local_verification'
    health['initiator'] = initiator if initiator in ['manual','continuous_clock','watchdog','schedule','local_verification'] else 'unknown'
    clock_id = os.environ.get('COLLECTION_CLOCK_RUN_ID','')
    if run_url and initiator=='continuous_clock' and clock_id.isdecimal():
        health['clockRunUrl']='https://github.com/'+os.environ['GITHUB_REPOSITORY']+'/actions/runs/'+clock_id
    health['clockDriver']=policy.get('clockDriver') if policy.get('continuousClockEnabled') else None
    failed = 0
    registry=json.loads((root / 'data/channels.json').read_text())['channels']
    youtube_early=prefetch_youtube(root,registry)
    for config in registry:
        path = (root / config['dataPath']).resolve()
        if not path.is_relative_to((root / 'data').resolve()):
            raise ValueError('Unsafe channel data path')
        previous = json.loads(path.read_text())
        try:
            prepared = base.apply_account_policy(reconcile(copy.deepcopy(previous)), config)
            apply_youtube_prefetch(prepared, config['id'], youtube_early)
            # Discover public URLs before per-post collectors visit known IDs.
            refresh_fallbacks(prepared)
            discoveries = copy.deepcopy(prepared.get('discovery', {}))
            data = base.collect(prepared) if config['id'] == 'cooked-dev' else extra.refresh(prepared)
            for platform, result in discoveries.items():
                current = data.setdefault('discovery', {}).get(platform, {})
                if result.get('method') in ('public_creator_embed', 'public_shorts_tab', 'public_youtube_inventory'):
                    result['feedStatus'] = current.get('status')
                    result['newVideos'] = result.get('newVideos', 0) + (0 if current.get('method') == result.get('method') else current.get('newVideos', 0))
                    if 'reportedPosts' in current: result['reportedPosts'] = current['reportedPosts']
                    data['discovery'][platform] = result
            for account in data['accounts']:
                if account.get('status') == 'unavailable' and any(
                    base.is_current(m) or grid_observed_in_run(m, run_key)
                    for obj in [account] + [v['posts'][account['id']] for v in data['videos'] if account['id'] in v['posts']]
                    for m in obj.get('metrics', {}).values()):
                    account.update(status='partial', lastSuccessAt=started, message='Some public metrics refreshed; publication inventory remains incomplete.')
            official_broker.refresh(data)
            reconcile(data)
            preserve_verified_inventory(data, previous)
            # Include fallback measurements in the same run's actual update count.
            data['cloudCollection']['metricsUpdated'] = {p:h['metricsUpdated'] for p,h in metric_health(data, started, run_key).items()}
            data['schedule'] = {'provider': 'GitHub Actions' if run_url else 'local_verification', 'intervalMinutes': policy['intervalMinutes'], 'cron': policy['cron']}
            data['cloudCollection']['runUrl'] = run_url
            validate(data)
            if config['id'] == 'cooked-dev':
                base.exports(data, path.parent)
                base.archive(data, path.parent)
                base.update_changes(data, directory=path.parent)
                write_json(path, data)
            else:
                extra.record(data, path.parent)
            platforms = metric_health(data, started, run_key)
            health['channels'][config['id']] = {'status': 'completed', 'checkedAt': started, 'platforms': platforms, 'metricsUpdated': sum(a['metricsUpdated'] for a in platforms.values())}
            print(json.dumps({'channel': config['id'], 'metricsUpdated': health['channels'][config['id']]['metricsUpdated'], 'platforms': platforms}))
        except Exception as error:
            failed += 1
            write_json(path, previous)
            health['channels'][config['id']] = {'status': 'failed', 'checkedAt': started, 'error': type(error).__name__, 'platforms': metric_health(previous, started, run_key), 'metricsUpdated': 0}
            print('::warning::Cloud collection failed for ' + config['id'] + '; original metric dates retained.')
    health['completedAt'] = datetime.datetime.now(datetime.timezone.utc).isoformat()
    health['inventoryAttentionRequired'] = any(p['inventoryAudit']['overdue'] for c in health['channels'].values() for p in c['platforms'].values())
    gaps = any(not p.get('inventoryComplete') or (p['postsKnown'] and p['viewsUpdated'] < p['postsKnown'])
               for channel in health['channels'].values() for p in channel['platforms'].values() if p.get('access') != 'inactive')
    health['status'] = 'completed_with_errors' if failed else 'completed_with_gaps' if gaps else 'completed'
    write_json(root / 'data/health.json', health)
    return failed


if __name__ == '__main__':
    sys.exit(1 if refresh() else 0)
