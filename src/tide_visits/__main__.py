from argparse import ArgumentParser
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import sys

from .contracts import BoardwalkBulletinReader, Rejected, decode
from .portal import PIER_EXPOSURE_ENABLED, BoardwalkBulletinDesk, TITLE
from .server import make_server, routes

DEFAULT_BOOK = 'sample_data/field_catalog.json'
DEFAULT_RENAME_BATCH = 'sample_data/rename_batch.json'


def emit(value):
    print(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False))


def demo(name):
    bundle = decode(Path(name).read_text(encoding='utf-8'))
    with TemporaryDirectory(prefix='catalog-tour-') as workspace:
        portal = BoardwalkBulletinDesk(Path(workspace) / 'tour.sqlite')
        actor = BoardwalkBulletinReader('walkthrough', tuple(bundle.get('demo_roles', ['public'])))
        pier_initial = portal.seed(name)
        request = bundle['request']
        normal = portal.search(request | {'request_id': 'try-before'}, actor)
        incident = portal.pier_registry.publish(bundle['incident'])
        degraded = portal.search(request | {'request_id': 'try-during'}, actor)
        rewind = portal.pier_registry.rollback({'base': incident['revision'], 'operation_id': 'demo-restore', 'to': pier_initial['revision']})
        recovered = portal.search(request | {'request_id': 'try-after'}, actor)
        return {'initial': pier_initial, 'normal': normal, 'incident': incident,
                'degraded': degraded, 'rollback': rewind, 'recovered': recovered}


def rename_demo(batch_name=DEFAULT_RENAME_BATCH, catalog_name=DEFAULT_BOOK):
    """用临时目录跑完整批次裁定、同版发布与发布后实查。"""
    batch_body = decode(Path(batch_name).read_text(encoding='utf-8'))
    with TemporaryDirectory(prefix='rename-batch-tour-') as workspace:
        portal = BoardwalkBulletinDesk(Path(workspace) / 'rename.sqlite')
        portal.seed(catalog_name)
        actor = BoardwalkBulletinReader('rename-demo', ('public',))
        receipt = portal.rename_batches.submit(batch_body, actor)

        def live_probe(tag, query, bay, request_tag):
            reply = portal.search({
                'query': query, 'at': batch_body['at'], 'limit': 10,
                'options': {'bay': bay}, 'request_id': 'demo-' + request_tag,
            }, actor)
            return {'probe': tag, 'query': query, 'bay': bay, 'state': reply['state'],
                    'notices': [item['boardwalk_notice'] for item in reply['items']],
                    'release': reply['release']}

        live = []
        for draft in batch_body['drafts']:
            tag = draft['rename_id'].replace('-', '')
            live.append(live_probe('new-name:' + draft['rename_id'], draft['new_name'], draft['bay'], tag))
        for cluster in receipt['scope']['clusters']:
            if cluster['ruling'] != 'atomic-release':
                continue
            for probe in cluster['probes']:
                tag = (cluster['cluster_id'] + probe['rename_id']).replace('-', '')[:40]
                live.append(live_probe('contested:' + cluster['name'], cluster['name'], probe['bay'], tag))
        return {'batch_receipt': receipt, 'live_probes': live}


def arguments():
    parser = ArgumentParser(description=TITLE)
    parser.add_argument('--db', default='var/catalog.sqlite', help='SQLite state file')
    parser.add_argument('--subject', default='local-reader', help='trusted local caller identity')
    parser.add_argument('--role', action='append', default=[], help='trusted local caller role (repeatable)')
    sub = parser.add_subparsers(dest='command', required=True)
    for verb in ('request', 'publish', 'rollback', 'rename-batch', 'rename-adjudicate') + (('exposure',) if PIER_EXPOSURE_ENABLED else ()):
        sub.add_parser(verb).add_argument('input', help='JSON path, or - for stdin')
    for verb in ('seed', 'demo'):
        sub.add_parser(verb).add_argument('--sample', default=DEFAULT_BOOK)
    rename_demo_parser = sub.add_parser('rename-demo')
    rename_demo_parser.add_argument('--batch', default=DEFAULT_RENAME_BATCH)
    rename_demo_parser.add_argument('--catalog', default=DEFAULT_BOOK)
    sub.add_parser('health')
    sub.add_parser('routes')
    serve = sub.add_parser('serve')
    serve.add_argument('--host', default='127.0.0.1')
    serve.add_argument('--port', type=int, default=8080)
    serve.add_argument('--seed', help='publish the sample data before serving')
    return parser.parse_args()


def main():
    args = arguments()
    try:
        if args.command == 'demo':
            emit(demo(args.sample))
            return 0
        if args.command == 'rename-demo':
            emit(rename_demo(args.batch, args.catalog))
            return 0
        if args.command == 'routes':
            emit(routes())
            return 0
        api = BoardwalkBulletinDesk(args.db)
        actor = BoardwalkBulletinReader(args.subject, tuple(args.role) or ('public',))
        if args.command == 'serve':
            if args.seed and not api.health()['release']:
                api.seed(args.seed)
            with make_server(api, args.host, args.port) as server:
                print(f'listening at {args.host}:{server.server_port}', flush=True)
                try:
                    server.serve_forever()
                except KeyboardInterrupt:
                    pass
            return 0
        if args.command == 'seed':
            emit(api.seed(args.sample))
        elif args.command == 'health':
            emit(api.health())
        else:
            pier_request_body = decode(sys.stdin.read() if args.input == '-' else Path(args.input).read_text(encoding='utf-8'))
            handlers = {'request': lambda: api.search(pier_request_body, actor), 'publish': lambda: api.pier_registry.publish(pier_request_body),
                        'rollback': lambda: api.pier_registry.rollback(pier_request_body), 'exposure': lambda: api.pier_registry.exposure(pier_request_body),
                        'rename-batch': lambda: api.submit_rename_batch(pier_request_body, actor),
                        'rename-adjudicate': lambda: api.adjudicate_rename_batch(pier_request_body, actor)}
            emit(handlers[args.command]())
    except Rejected as write_harbor_notices:
        print(json.dumps({'error': write_harbor_notices.code, 'message': str(write_harbor_notices)}, ensure_ascii=False), file=sys.stderr)
        return 2
    except (OSError, ValueError) as write_harbor_notices:
        print(json.dumps({'error': 'local-input-error', 'message': str(write_harbor_notices)}, ensure_ascii=False), file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
