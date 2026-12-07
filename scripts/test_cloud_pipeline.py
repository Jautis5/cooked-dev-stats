import copy, json, pathlib, subprocess, tempfile, unittest
from unittest.mock import patch
from snapshot_merge import merge_snapshot, validate
from publish_refresh import publish
from refresh_all import include_facebook_public_counters, metric_health
from import_channel_capture import FACEBOOK_GRID_VIEWS, collection_run_key, merge as import_channel_capture


def metric(value, at, source='https://example.com/video'):
    return {'value': value, 'at': at, 'source': source, 'approximate': False}


def fixture():
    return {'version': 1, 'accounts': [{'id': 'youtube', 'name': 'YouTube', 'url': 'https://example.com/channel', 'status': 'partial', 'metrics': {}}],
            'videos': [{'id': 'v1', 'number': 1, 'title': 'A video', 'caption': 'A video', 'assetUrl': None, 'posts': {'youtube': {'id': 'abcdefghijk', 'url': 'https://example.com/video', 'metrics': {'views': metric(10, '2026-10-20T09:00:00Z')}}}}],
            'lastAttemptAt': '2026-10-20T09:00:00Z', 'history': []}


class FacebookPublicCounterHealthTests(unittest.TestCase):
    def test_public_grid_stays_distinct_and_counts_only_in_the_correct_run_attempt(self):
        account_url = 'https://www.facebook.com/profile.php?id=456'
        post_url = 'https://www.facebook.com/reel/123'
        started = '2026-12-07T10:41:00Z'
        grid_at = '2026-12-07T10:39:42Z'
        player_at = '2026-12-07T10:43:35Z'
        views = metric(204, '2026-11-23T08:16:41Z', post_url)
        player = metric(82, '2026-12-07T10:05:38Z', post_url)
        data = {
            'version': 1, 'channelId': 'facebook-grid-test',
            'accounts': [{'id': 'facebook', 'name': 'Facebook', 'url': account_url, 'status': 'unavailable'}],
            'videos': [{'id': 'fb-123', 'number': 1, 'posts': {'facebook': {
                'id': '123', 'url': post_url, 'metrics': {'views': views, 'facebookPublicVideoViews': player}}}}],
            'discovery': {'facebook': {'status': 'session_required', 'complete': False}},
            'cloudCollection': {'metricsUpdated': {'facebook': 0}},
        }
        with patch.dict('os.environ', {'GITHUB_RUN_ID': '47801622321', 'GITHUB_RUN_ATTEMPT': '2'}):
            run_key = collection_run_key()
        capture = {'channelId': 'facebook-grid-test', 'platforms': {'facebook': {
            'accountUrl': account_url, 'browserProfile': 'github-actions-anonymous', 'observedAt': grid_at,
            'collectionRunKey': run_key, 'completeList': False,
            'posts': [{'id': '123', 'url': post_url+'/', 'caption': 'Verified public video', 'public': True,
                       'isVideo': True, 'ownerPageId': '456', 'metrics': {
                           FACEBOOK_GRID_VIEWS: {'value': 1500, 'approximate': True, 'displayValue': '1.5K'}}}]}}}

        merged = import_channel_capture(data, capture)

        metrics = merged['videos'][0]['posts']['facebook']['metrics']
        self.assertEqual(metrics['views'], views)
        self.assertEqual(metrics['facebookPublicVideoViews'], player)
        self.assertEqual(metrics[FACEBOOK_GRID_VIEWS]['at'], grid_at)
        self.assertEqual(metrics[FACEBOOK_GRID_VIEWS]['source'], post_url)
        self.assertEqual(metrics[FACEBOOK_GRID_VIEWS]['evidenceUrl'], account_url + '&sk=reels_tab')
        self.assertEqual(metrics[FACEBOOK_GRID_VIEWS]['displayValue'], '1.5K')
        self.assertTrue(metrics[FACEBOOK_GRID_VIEWS]['approximate'])
        report = metric_health(merged, started, run_key)['facebook']
        self.assertEqual(report['metricCoverage'][FACEBOOK_GRID_VIEWS]['updated'], 1)
        self.assertEqual(report['viewsUpdated'], 0)
        self.assertEqual(report['metricCoverage']['facebookPublicVideoViews']['updated'], 0)
        self.assertFalse(report['inventoryComplete'])
        self.assertEqual(metric_health(merged, started, '47801622321:1')['facebook']['metricsUpdated'], 0)
        self.assertEqual(metric_health(merged, started)['facebook']['metricsUpdated'], 0)

        metrics['facebookPublicVideoViews'] = metric(90, player_at, post_url)
        channel = {'status': 'completed', 'platforms': {'facebook': report}, 'metricsUpdated': 1}
        health = {'startedAt': started, 'completedAt': player_at, 'collectionRunKey': run_key,
                  'channels': {'facebook-grid-test': channel}}
        include_facebook_public_counters(merged, health, 'facebook-grid-test', player_at)
        self.assertEqual(channel['metricsUpdated'], 2)
        self.assertEqual(channel['platforms']['facebook']['metricCoverage'][FACEBOOK_GRID_VIEWS]['updated'], 1)
        self.assertEqual(channel['platforms']['facebook']['viewsUpdated'], 0)

        capture['platforms']['facebook']['posts'][0]['metrics'] = {'views': 1}
        with self.assertRaisesRegex(ValueError, 'Unsupported cloud grid metric'):
            import_channel_capture(data, capture)

    def test_later_public_counter_is_counted_without_replacing_standard_views(self):
        started = '2026-12-07T01:52:00Z'
        cloud_done = '2026-12-07T01:59:41Z'
        public_counter_at = '2026-12-07T01:59:53Z'
        account = {'id': 'facebook', 'name': 'Facebook', 'status': 'unavailable'}
        views = metric(204, '2026-11-23T08:16:41Z')
        data = {
            'accounts': [account],
            'videos': [{'posts': {'facebook': {'metrics': {'views': views}}}}],
            'discovery': {'facebook': {'status': 'session_required', 'complete': False}},
            'cloudCollection': {'metricsUpdated': {'facebook': 0}},
        }
        report = {'status': 'completed', 'platforms': metric_health(data, started), 'metricsUpdated': 0}
        health = {'startedAt': started, 'completedAt': cloud_done, 'status': 'completed_with_gaps',
                  'channels': {'cooked-dev': report}}
        metrics = data['videos'][0]['posts']['facebook']['metrics']
        metrics['facebookPublicVideoViews'] = metric(0, public_counter_at)

        include_facebook_public_counters(data, health, 'cooked-dev', public_counter_at)

        facebook = report['platforms']['facebook']
        self.assertEqual(facebook['metricCoverage']['facebookPublicVideoViews']['updated'], 1)
        self.assertEqual(facebook['viewsUpdated'], 0)
        self.assertIs(metrics['views'], views)
        self.assertEqual(metrics['views']['at'], '2026-11-23T08:16:41Z')
        self.assertEqual(report['metricsUpdated'], 1)
        self.assertEqual(data['cloudCollection']['metricsUpdated']['facebook'], 1)
        self.assertEqual(health['completedAt'], public_counter_at)
        self.assertEqual(health['status'], 'completed_with_gaps')
        self.assertEqual(facebook['status'], 'partial')
        self.assertEqual(facebook['access'], 'authorization_required')
        self.assertFalse(facebook['inventoryComplete'])


class MergeTests(unittest.TestCase):
    def test_newest_values_and_remote_asset_survive(self):
        remote = fixture(); candidate = copy.deepcopy(remote)
        remote['videos'][0]['assetUrl'] = 'https://drive.google.com/verified-original'
        remote['videos'][0]['posts']['youtube']['metrics']['likes'] = metric(4, '2026-10-20T11:00:00Z')
        candidate['videos'][0]['posts']['youtube']['metrics']['views'] = metric(20, '2026-10-20T10:00:00Z')
        candidate['videos'][0]['posts']['youtube']['metrics']['likes'] = metric(1, '2026-10-20T08:00:00Z')
        out = merge_snapshot(remote, candidate)
        self.assertEqual(out['videos'][0]['assetUrl'], remote['videos'][0]['assetUrl'])
        self.assertEqual(out['videos'][0]['posts']['youtube']['metrics']['views']['value'], 20)
        self.assertEqual(out['videos'][0]['posts']['youtube']['metrics']['likes']['value'], 4)
        self.assertEqual(remote['videos'][0]['posts']['youtube']['metrics']['views']['value'], 10)

    def test_removed_record_is_not_resurrected(self):
        base = fixture(); remote = copy.deepcopy(base); remote['videos'] = []
        self.assertEqual(merge_snapshot(remote, base, base)['videos'], [])

    def test_equal_ids_on_different_channels_are_never_merged(self):
        a = fixture(); b = fixture(); b['channelId'] = 'indian-builds'
        with self.assertRaises(ValueError): merge_snapshot(a, b)

    def test_metric_origin_and_unknown_are_not_forged(self):
        a = fixture(); b = copy.deepcopy(a)
        b['videos'][0]['posts']['youtube']['metrics']['views'] = metric(0, '2026-10-20T11:00:00Z', 'https://wrong.example')
        self.assertEqual(merge_snapshot(a, b)['videos'][0]['posts']['youtube']['metrics']['views']['value'], 10)
        b['videos'][0]['posts']['youtube']['metrics']['views'] = metric(None, '2026-10-20T11:00:00Z')
        self.assertEqual(merge_snapshot(a, b)['videos'][0]['posts']['youtube']['metrics']['views']['value'], 10)
        b['videos'][0]['posts']['youtube']['metrics']['views'] = metric(0, '2026-10-20T11:00:00Z')
        self.assertEqual(merge_snapshot(a, b)['videos'][0]['posts']['youtube']['metrics']['views']['value'], 0)
        validate(merge_snapshot(a, b))

    def test_duplicate_post_is_not_adopted_under_another_video(self):
        a = fixture(); b = copy.deepcopy(a); b['videos'][0]['id'] = 'new-wrapper'
        self.assertEqual(len(merge_snapshot(a, b)['videos']), 1)

    def test_actual_git_push_race_retains_both_updates(self):
        def git(root, *args):
            return subprocess.run(['git', '-C', str(root), *args], check=True, capture_output=True, text=True).stdout.strip()
        with tempfile.TemporaryDirectory() as folder:
            root = pathlib.Path(folder); remote = root / 'remote.git'; writer = root / 'writer'; other = root / 'other'
            subprocess.run(['git', 'init', '--bare', '--initial-branch=main', str(remote)], check=True, capture_output=True)
            subprocess.run(['git', 'clone', str(remote), str(writer)], check=True, capture_output=True)
            for key, value in [('user.name', 'Test'), ('user.email', 'test@example.com')]: git(writer, 'config', key, value)
            (writer / 'data').mkdir(); (writer / 'data/channels.json').write_text(json.dumps({'channels': [{'id': 'cooked-dev', 'dataPath': 'data/latest.json'}]}))
            (writer / 'data/latest.json').write_text(json.dumps(fixture()))
            (writer / 'README.md').write_text('source v1')
            git(writer, 'add', '.'); git(writer, 'commit', '-m', 'seed'); git(writer, 'push', 'origin', 'main')
            subprocess.run(['git', 'clone', str(remote), str(other)], check=True, capture_output=True)
            for key, value in [('user.name', 'Other'), ('user.email', 'other@example.com')]: git(other, 'config', key, value)
            candidate = fixture(); candidate['lastAttemptAt'] = '2026-10-20T10:00:00Z'
            candidate['videos'][0]['posts']['youtube']['metrics']['views'] = metric(20, '2026-10-20T10:00:00Z')
            (writer / 'data/latest.json').write_text(json.dumps(candidate))
            def race(attempt):
                if attempt: return
                changed = fixture(); changed['videos'][0]['assetUrl'] = 'https://drive.google.com/concurrent-original'
                changed['videos'][0]['posts']['youtube']['metrics']['likes'] = metric(9, '2026-10-20T11:00:00Z')
                (other / 'data/latest.json').write_text(json.dumps(changed)); (other / 'README.md').write_text('source v2')
                git(other, 'add', '.'); git(other, 'commit', '-m', 'concurrent browser update'); git(other, 'push', 'origin', 'main')
            commit = publish(writer, before_push=race)
            output = json.loads(git(remote, 'show', 'main:data/latest.json'))
            self.assertEqual(output['videos'][0]['assetUrl'], 'https://drive.google.com/concurrent-original')
            self.assertEqual(output['videos'][0]['posts']['youtube']['metrics']['views']['value'], 20)
            self.assertEqual(output['videos'][0]['posts']['youtube']['metrics']['likes']['value'], 9)
            self.assertEqual(git(remote, 'show', 'main:README.md'), 'source v2')
            self.assertEqual(git(remote, 'rev-parse', 'main'), commit)
            self.assertEqual(json.loads((writer / 'data/latest.json').read_text()), candidate, 'Caller checkout must remain unchanged')

    def test_cloud_and_browser_health_survive_concurrent_publish(self):
        def git(root,*args):
            return subprocess.run(['git','-C',str(root),*args],check=True,capture_output=True,text=True).stdout.strip()
        with tempfile.TemporaryDirectory() as folder:
            root=pathlib.Path(folder);remote=root/'remote.git';writer=root/'writer';other=root/'other'
            subprocess.run(['git','init','--bare','--initial-branch=main',str(remote)],check=True,capture_output=True)
            subprocess.run(['git','clone',str(remote),str(writer)],check=True,capture_output=True)
            for key,val in [('user.name','Test'),('user.email','test@example.com')]:git(writer,'config',key,val)
            (writer/'data').mkdir();(writer/'data/channels.json').write_text(json.dumps({'channels':[{'id':'cooked-dev','dataPath':'data/latest.json'}]}));(writer/'data/latest.json').write_text(json.dumps(fixture()))
            old={'provider':'GitHub Actions','completedAt':'2026-10-20T09:00:00Z'};(writer/'data/health.json').write_text(json.dumps(old))
            git(writer,'add','.');git(writer,'commit','-m','seed');git(writer,'push','origin','main')
            subprocess.run(['git','clone',str(remote),str(other)],check=True,capture_output=True)
            for key,val in [('user.name','Other'),('user.email','other@example.com')]:git(other,'config',key,val)
            browser={'provider':'authorized_local_browser','completedAt':'2026-10-20T10:00:00Z'};(writer/'data/browser-health.json').write_text(json.dumps(browser))
            def race(attempt):
                if attempt:return
                newer={'provider':'GitHub Actions','completedAt':'2026-10-20T11:00:00Z'};(other/'data/health.json').write_text(json.dumps(newer));git(other,'add','.');git(other,'commit','-m','new cloud');git(other,'push','origin','main')
            publish(writer,before_push=race)
            self.assertEqual(json.loads(git(remote,'show','main:data/health.json'))['completedAt'],'2026-10-20T11:00:00Z')
            self.assertEqual(json.loads(git(remote,'show','main:data/browser-health.json')),browser)

    def test_publication_moves_keep_new_metrics_and_measured_zero(self):
        for candidate_already_joined in [False, True]:
            with self.subTest(candidate_already_joined=candidate_already_joined), tempfile.TemporaryDirectory() as folder:
                from publications import reconcile
                def git(root, *args):
                    return subprocess.run(['git', '-C', str(root), *args], check=True, capture_output=True, text=True).stdout.strip()
                root = pathlib.Path(folder); remote = root / 'remote.git'; writer = root / 'writer'
                subprocess.run(['git', 'init', '--bare', '--initial-branch=main', str(remote)], check=True, capture_output=True)
                subprocess.run(['git', 'clone', str(remote), str(writer)], check=True, capture_output=True)
                git(writer, 'config', 'user.name', 'Test'); git(writer, 'config', 'user.email', 'test@example.com')
                data = fixture()
                data['channelId'] = 'cooked-dev'
                data['accounts'].append({'id':'x', 'name':'X', 'handle':'right', 'url':'https://x.com/right', 'status':'partial', 'metrics':{}})
                url = 'https://x.com/right/status/123'
                data['videos'].append({'id':'cloud-x', 'number':2, 'title':'New public post', 'posts':{'x':{'id':'123', 'url':url, 'metrics':{
                    'views':metric(10, '2026-10-20T09:00:00Z', url), 'likes':metric(9, '2026-10-20T11:00:00Z', url)}}}})
                ledger = {'groups':[{'id':'verified-original', 'channelId':'cooked-dev', 'videoId':'v1', 'number':1,
                    'caption':'A video', 'verifiedAt':'2026-10-20T09:30:00Z', 'evidence':'Original clip verified',
                    'owners':{'x':'right'}, 'posts':{'x':url}}]}
                (writer / 'data').mkdir()
                (writer / 'data/channels.json').write_text(json.dumps({'channels':[{'id':'cooked-dev', 'dataPath':'data/latest.json'}]}))
                (writer / 'data/latest.json').write_text(json.dumps(data))
                (writer / 'data/publications.json').write_text(json.dumps(ledger))
                git(writer, 'add', '.'); git(writer, 'commit', '-m', 'verified ledger awaiting reconciliation'); git(writer, 'push', 'origin', 'main')
                candidate = copy.deepcopy(data)
                if candidate_already_joined: reconcile(candidate, ledger)
                post = next(v['posts']['x'] for v in candidate['videos'] if 'x' in v['posts'])
                post['metrics'].update(views=metric(25, '2026-10-20T10:00:00Z', url),
                    likes=metric(1, '2026-10-20T08:00:00Z', url), saves=metric(0, '2026-10-20T10:00:00Z', url))
                (writer / 'data/latest.json').write_text(json.dumps(candidate))
                publish(writer)
                output = json.loads(git(remote, 'show', 'main:data/latest.json'))
                self.assertEqual(len(output['videos']), 1)
                observed = output['videos'][0]['posts']['x']['metrics']
                self.assertEqual(observed['views'], metric(25, '2026-10-20T10:00:00Z', url))
                self.assertEqual(observed['likes'], metric(9, '2026-10-20T11:00:00Z', url))
                self.assertEqual(observed['saves'], metric(0, '2026-10-20T10:00:00Z', url))
                self.assertEqual(json.loads((writer / 'data/latest.json').read_text()), candidate)



class PublicYouTubeTests(unittest.TestCase):
    def test_only_verified_public_video_can_update(self):
        import collect
        post = fixture()['videos'][0]['posts']['youtube']
        response = {'videoDetails': {'videoId': post['id'], 'channelId': 'correct', 'viewCount': '25'}, 'playabilityStatus': {'status': 'OK'}}
        with patch.object(collect, 'request', return_value='var ytInitialPlayerResponse = ' + json.dumps(response) + ';'):
            self.assertEqual(collect.youtube_video(copy.deepcopy(post), 'correct')['metrics']['views']['value'], 25)
            with self.assertRaises(ValueError): collect.youtube_video(copy.deepcopy(post), 'wrong')
        response['playabilityStatus']['status'] = 'LOGIN_REQUIRED'
        with patch.object(collect, 'request', return_value='var ytInitialPlayerResponse = ' + json.dumps(response) + ';'):
            with self.assertRaises(ValueError): collect.youtube_video(copy.deepcopy(post), 'correct')

class YouTubeEarlyReadTests(unittest.TestCase):
    def test_channel_scoped_results_keep_actual_dates_zero_and_failures(self):
        from refresh_all import prefetch_youtube, apply_youtube_prefetch
        with tempfile.TemporaryDirectory() as folder:
            root=pathlib.Path(folder);(root/'data').mkdir()
            registry=[]
            for channel,letter in [('one','a'),('two','b')]:
                owner='UC'+letter*22
                data={'accounts':[{'id':'youtube','url':'https://www.youtube.com/channel/'+owner}],
                    'videos':[{'posts':{'youtube':{'id':'abcdefghijk','url':'https://www.youtube.com/shorts/abcdefghijk','metrics':{'likes':metric(7,'2026-10-20T09:00:00Z')}}}}]}
                (root/'data'/f'{channel}.json').write_text(json.dumps(data));registry.append({'id':channel,'dataPath':f'data/{channel}.json'})
            def read(post,owner):
                self.assertEqual(post['metrics'],{})
                if owner.endswith('b'*22):raise TimeoutError('Public read failed')
                post['metrics']={'likes':metric(0,'2026-10-20T10:00:00Z',post['url'])};return post
            found=prefetch_youtube(root,registry,read)
            one=json.loads((root/'data/one.json').read_text());two=json.loads((root/'data/two.json').read_text())
            apply_youtube_prefetch(one,'one',found);apply_youtube_prefetch(two,'two',found)
            self.assertEqual(one['videos'][0]['posts']['youtube']['metrics']['likes']['value'],0)
            self.assertEqual(two['videos'][0]['posts']['youtube']['metrics']['likes']['value'],7)
            self.assertEqual(json.loads((root/'data/one.json').read_text())['videos'][0]['posts']['youtube']['metrics']['likes']['value'],7)
    def test_newer_existing_metric_survives_earlier_prefetch(self):
        from refresh_all import apply_youtube_prefetch
        data=fixture();post=data['videos'][0]['posts']['youtube'];post['metrics']['likes']=metric(9,'2026-10-20T11:00:00Z')
        apply_youtube_prefetch(data,'one',{('one',post['id']):{'likes':metric(0,'2026-10-20T10:00:00Z')}})
        self.assertEqual(post['metrics']['likes']['value'],9)
    def test_registered_video_url_must_match_the_id_before_fetch(self):
        from refresh_all import prefetch_youtube
        with tempfile.TemporaryDirectory() as folder:
            root=pathlib.Path(folder);(root/'data').mkdir()
            data=fixture();data['accounts'][0]['url']='https://www.youtube.com/channel/UC'+'a'*22
            data['videos'][0]['posts']['youtube']['url']='https://www.youtube.com/shorts/otherwrong1'
            (root/'data/feed.json').write_text(json.dumps(data))
            reader=unittest.mock.Mock()
            self.assertEqual(prefetch_youtube(root,[{'id':'one','dataPath':'data/feed.json'}],reader),{})
            reader.assert_not_called()

if __name__ == '__main__': unittest.main()
