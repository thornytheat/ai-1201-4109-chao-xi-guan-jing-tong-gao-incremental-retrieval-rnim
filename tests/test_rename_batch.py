"""M8 栈道更名批次：范围裁定、同版发布、幂等重试与发布后实查。"""

from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from threading import Thread
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import json
from pathlib import Path

from tests.fixtures_local import CatalogCase
from tide_visits.contracts import Rejected
from tide_visits.portal import BoardwalkBulletinDesk
from tide_visits.server import Credentials, make_server

BATCH_PATH = Path(__file__).resolve().parents[1] / 'sample_data' / 'rename_batch.json'
AT = 1796100000


def load_batch():
    return json.loads(BATCH_PATH.read_text(encoding='utf-8'))


class TestRenameBatchAdjudication(CatalogCase):
    def setUp(self):
        super().setUp()
        self.batch = load_batch()

    def submit(self, body=None, actor=None):
        return self.portal.rename_batches.submit(body or self.batch, actor or self.reader)

    def batch_table_count(self):
        with self.portal.pier_registry.pier_connections.transaction() as db:
            exists = db.execute((
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='rename_batches'")).fetchone()
            if not exists:
                return 0
            return db.execute('SELECT COUNT(*) FROM rename_batches').fetchone()[0]

    @property
    def operation_id(self):
        return 'rename-batch-' + self.batch['batch_id']

    def test_sample_batch_rules_scope_and_publishes_one_atomic_release(self):
        receipt = self.submit()
        self.assertEqual(receipt['status'], 'released')
        self.assertEqual(receipt['base'], 1)
        self.assertEqual(receipt['release'], {
            'revision': 2, 'parent': 1, 'upserted': 3, 'withdrawn': 0, 'retired': 0})
        scope = receipt['scope']
        self.assertEqual(scope['submitted'], 4)
        self.assertEqual(scope['released'], [
            'rn-dongdi-01', 'rn-yueya-n-03', 'rn-yueya-s-04'])
        self.assertEqual([held['rename_id'] for held in scope['held']], ['rn-wuwan-02'])
        self.assertEqual(scope['held'][0]['reason'], 'new-name-trial-miss')
        self.assertFalse(scope['held'][0]['trial']['passed'])
        self.assertEqual(scope['held'][0]['trial']['returned'], [])

        cluster = scope['clusters'][0]
        self.assertEqual(cluster['cluster_id'], 'contested-cluster-01')
        self.assertEqual(cluster['name'], '月牙湾栈道')
        self.assertEqual(cluster['member_ids'], ['rn-yueya-n-03', 'rn-yueya-s-04'])
        self.assertEqual(cluster['ruling'], 'atomic-release')
        self.assertTrue(all(probe['passed'] for probe in cluster['probes']))
        self.assertEqual({probe['bay']: probe['target'] for probe in cluster['probes']},
                         {'north': 'pier-notice-c', 'south': 'southern-boardwalk'})

        self.assertTrue(receipt['verification']['ok'])
        self.assertEqual(receipt['verification']['passed'], receipt['verification']['checked'])
        self.assertEqual(self.portal.pier_registry.current_pier(), 2)
        self.assertEqual(self.batch_table_count(), 1)

    def test_post_publish_live_search_finds_every_cleared_new_name(self):
        self.submit()
        cases = [
            ('东汀云栈', 'north', 'pier-notice-a', 2),
            ('北屿观潮栈', 'north', 'pier-notice-c', 2),
            ('南湾听潮栈', 'south', 'southern-boardwalk', 2),
            ('月牙湾栈道', 'north', 'pier-notice-c', 2),
            ('月牙湾栈道', 'south', 'southern-boardwalk', 2),
        ]
        for index, (query, bay, target, row_version) in enumerate(cases):
            reply = self.perform(query=query, options={'bay': bay},
                                 request_id=f'rb-test-live-{index}')
            self.assertEqual(reply['state'], 'notice-current', query)
            items = {item['boardwalk_notice']: item for item in reply['items']}
            self.assertIn(target, items, query)
            self.assertEqual(items[target]['row_version'], row_version)
            self.assertEqual(items[target]['area'], bay)

        # 裁定挂起的坏更名：发布后用新称在指定海湾仍然查不到对应栈道。
        bad = self.perform(query='雾湾寻踪栈', options={'bay': 'north'},
                           request_id='rb-test-bad-name')
        self.assertEqual(bad['state'], 'await-updated-notice')
        self.assertEqual(bad['items'], [])

        # 旧称与通用检索不受影响，未改写的行仍指向上一版行版本。
        old = self.perform(query='tide path', options={'bay': 'north'},
                           request_id='rb-test-old-terms')
        self.assertEqual(old['state'], 'notice-current')
        versions = {item['boardwalk_notice']: item['row_version'] for item in old['items']}
        self.assertEqual(versions['pier-notice-a'], 2)
        self.assertEqual(versions['retracted-notice'], 1)

    def test_retry_returns_original_receipt_and_does_not_republish(self):
        first = self.submit()
        repeated = self.submit()
        self.assertEqual(first, repeated)
        self.assertEqual(self.portal.pier_registry.current_pier(), 2)

        # 模拟新进程重新打开同一数据目录：批次回执持久化，重试仍返回原结果。
        reopened = BoardwalkBulletinDesk(self.path)
        cross_process = reopened.rename_batches.submit(load_batch(), self.reader)
        self.assertEqual(first, cross_process)
        self.assertEqual(reopened.pier_registry.current_pier(), 2)

        with self.portal.pier_registry.pier_connections.transaction() as db:
            revisions = db.execute('SELECT COUNT(*) FROM revisions').fetchone()[0]
            operations = [row[0] for row in db.execute('SELECT token FROM operations')]
            batches = db.execute('SELECT COUNT(*) FROM rename_batches').fetchone()[0]
        self.assertEqual(revisions, 3)  # 0 初始占位 + 1 种子 + 2 批次
        self.assertEqual(operations, ['initial-catalog', self.operation_id])
        self.assertEqual(batches, 1)

    def test_same_batch_id_with_different_content_conflicts(self):
        self.submit()
        changed = load_batch()
        changed['drafts'] = [dict(changed['drafts'][0])]
        changed['drafts'][0]['rename_id'] = 'rn-changed-manuscript'
        with self.assertRaises(Rejected) as fault:
            self.submit(changed)
        self.assertEqual(fault.exception.code, 'batch-id-in-use')
        self.assertEqual(fault.exception.status, 409)
        self.assertEqual(self.portal.pier_registry.current_pier(), 2)
        self.assertEqual(self.batch_table_count(), 1)

    def test_preview_adjudicates_scope_without_advancing_release(self):
        report = self.portal.rename_batches.preview(self.batch, self.reader)
        self.assertEqual(report['status'], 'adjudicated')
        self.assertEqual(report['current_release'], 1)
        self.assertEqual(report['released'], [
            'rn-dongdi-01', 'rn-yueya-n-03', 'rn-yueya-s-04'])
        self.assertEqual(report['held'][0]['rename_id'], 'rn-wuwan-02')
        self.assertEqual(report['held'][0]['reason'], 'new-name-trial-miss')
        self.assertEqual(self.portal.pier_registry.current_pier(), 1)
        self.assertEqual(self.batch_table_count(), 0)

    def test_failed_publication_atomically_keeps_previous_version(self):
        batch = load_batch()
        batch['base'] = 99  # 与当前版本 1 不符
        with self.assertRaises(Rejected) as fault:
            self.submit(batch)
        self.assertEqual(fault.exception.code, 'stale-base')
        self.assertEqual(fault.exception.status, 409)
        self.assertEqual(self.portal.pier_registry.current_pier(), 1)

        reply = self.perform(request_id='rb-after-failed-batch')
        self.assertEqual(reply['state'], 'notice-current')
        self.assertEqual(reply['release'], 1)
        self.assertEqual(self.batch_table_count(), 0)

    def test_contested_cluster_is_held_as_a_unit_when_one_bay_cannot_route(self):
        catalog = self.sample
        north = next(row for row in catalog['initial']['upsert'] if row['id'] == 'pier-notice-c')
        south = next(row for row in catalog['initial']['upsert'] if row['id'] == 'southern-boardwalk')
        north_notice = dict(north)
        north_notice['boardwalk_bulletin_terms'] = list(north['boardwalk_bulletin_terms']) + ['北争栈', '争名栈']
        north_notice['bulletin_sequence'] = 8
        south_notice = dict(south)
        south_notice['boardwalk_bulletin_terms'] = list(south['boardwalk_bulletin_terms']) + ['南争栈']
        south_notice['bulletin_sequence'] = 9
        batch = {
            'batch_id': 'rename-cluster-hold-drill',
            'base': 1,
            'at': AT,
            'drafts': [
                {'rename_id': 'rn-cn', 'target': 'pier-notice-c', 'bay': 'north',
                 'new_name': '北争栈', 'colloquial_names': ['争名栈'], 'notice': north_notice},
                {'rename_id': 'rn-cs', 'target': 'southern-boardwalk', 'bay': 'south',
                 'new_name': '南争栈', 'colloquial_names': ['争名栈'], 'notice': south_notice},
            ],
        }
        receipt = self.submit(batch)
        self.assertEqual(receipt['status'], 'nothing-released')
        self.assertEqual(receipt['scope']['released'], [])
        self.assertEqual(
            {held['rename_id']: held['reason'] for held in receipt['scope']['held']},
            {'rn-cn': 'contested-cluster-incomplete',
             'rn-cs': 'contested-cluster-incomplete'})
        cluster = receipt['scope']['clusters'][0]
        self.assertEqual(cluster['ruling'], 'cluster-held')
        south_probe = next(probe for probe in cluster['probes'] if probe['rename_id'] == 'rn-cs')
        self.assertFalse(south_probe['passed'])
        self.assertFalse(south_probe['trial_passed'])
        self.assertEqual(south_probe['trial_returned'], [])
        self.assertEqual(self.portal.pier_registry.current_pier(), 1)

        # 整簇未发：两侧官方新称都不可检索，杜绝只发一侧导致指错路。
        for query, bay, request_id in (('北争栈', 'north', 'rb-cluster-hold-n'),
                                       ('南争栈', 'south', 'rb-cluster-hold-s')):
            reply = self.perform(query=query, options={'bay': bay}, request_id=request_id)
            self.assertEqual(reply['items'], [])

    def test_concurrent_retries_share_one_batch_release(self):
        with ThreadPoolExecutor(max_workers=3) as workers:
            receipts = list(workers.map(lambda _: self.submit(), range(3)))
        self.assertEqual(len({receipt['receipt'] for receipt in receipts}), 1)
        self.assertEqual(self.portal.pier_registry.current_pier(), 2)
        with self.portal.pier_registry.pier_connections.transaction() as db:
            count = db.execute(
                'SELECT COUNT(*) FROM operations WHERE token=?',
                (self.operation_id,)).fetchone()[0]
            batches = db.execute('SELECT COUNT(*) FROM rename_batches').fetchone()[0]
        self.assertEqual(count, 1)
        self.assertEqual(batches, 1)

    def test_malformed_batch_document_is_rejected(self):
        with self.assertRaises(Rejected) as fault:
            self.submit({'batch_id': 'bad', 'at': AT, 'drafts': []})
        self.assertEqual(fault.exception.code, 'invalid-drafts')
        with self.assertRaises(Rejected):
            self.submit({'batch_id': 'bad', 'at': AT, 'drafts': [
                {'rename_id': 'x', 'target': 'pier-notice-a', 'bay': 'north',
                 'new_name': '名', 'notice': {'id': 'other-id'}}]})


class TestRenameBatchHttp(CatalogCase):
    def setUp(self):
        super().setUp()
        authority = Credentials('rename-batch-key', ())
        self.http = make_server(self.portal, credentials=authority)
        thread = Thread(target=self.http.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 1)
        self.addCleanup(self.http.server_close)
        self.addCleanup(self.http.shutdown)
        self.origin = f'http://127.0.0.1:{self.http.server_port}'
        self.batch = load_batch()

    def call(self, path, data=None, credential=None):
        headers = {'Content-Type': 'application/json'} if data is not None else {}
        if credential:
            headers['Authorization'] = 'Bearer ' + credential
        payload = None if data is None else json.dumps(data).encode('utf-8')
        request = Request(self.origin + path, data=payload, headers=headers)
        try:
            result = urlopen(request, timeout=5)
        except HTTPError as error:
            result = error
        with result:
            return result.status, json.load(result)

    def test_route_is_registered_and_requires_operator(self):
        status, inventory = self.call('/routes')
        self.assertEqual(status, 200)
        self.assertIn('/api/rename-batches', inventory['routes']['POST'])
        status, denied = self.call('/api/rename-batches', self.batch)
        self.assertEqual((status, denied['error']), (403, 'operator-required'))

    def test_http_submit_retry_and_live_query(self):
        status, receipt = self.call('/api/rename-batches', self.batch, 'rename-batch-key')
        self.assertEqual(status, 200)
        self.assertEqual(receipt['status'], 'released')
        self.assertEqual(receipt['release']['revision'], 2)
        self.assertTrue(receipt['verification']['ok'])

        status, replay = self.call('/api/rename-batches', self.batch, 'rename-batch-key')
        self.assertEqual(status, 200)
        self.assertEqual(replay, receipt)

        status, search = self.call('/api/bays/notices', {
            'query': '东汀云栈', 'at': AT, 'limit': 10,
            'options': {'bay': 'north'}, 'request_id': 'http-rename-dongdi'})
        self.assertEqual(status, 200)
        self.assertIn('pier-notice-a', [item['boardwalk_notice'] for item in search['items']])

        connection = HTTPConnection('127.0.0.1', self.http.server_port, timeout=3)
        self.addCleanup(connection.close)
        connection.request('POST', '/api/rename-batches',
                           body=json.dumps(self.batch).encode('utf-8'),
                           headers={'Content-Type': 'application/json'})
        response = connection.getresponse()
        self.assertEqual(response.status, 403)  # 无凭据的裸连接同样被拒
