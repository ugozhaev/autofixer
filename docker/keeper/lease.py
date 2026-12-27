"""Keep an ephemeral Keeper lease alive only while the controller holds stdin."""
import json
import os
import re
import sys
from uuid import UUID

KEY_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}')


def acquire(client, key, token, previous):
    if not isinstance(key, str) or not KEY_RE.fullmatch(key) or '..' in key or '/' in key:
        raise ValueError('invalid lease key')
    token = str(UUID(token))
    root = '/autofixer/' + key
    client.ensure_path(root)
    data, stat = client.get(root)
    if previous is not None and (
        type(previous) is not int
        or not 1 <= previous <= stat.version
        or data != f'{stat.version}:{token}'.encode()
    ):
        return False
    number = stat.version + 1
    value = f'{number}:{token}'.encode()
    path = root + '/owner'
    txn = client.transaction()
    txn.set_data(root, value, version=stat.version)
    txn.create(path, value, ephemeral=True)
    if any(isinstance(item, Exception) for item in txn.commit()):
        return None
    return number, path, value


def main():
    from kazoo.client import KazooClient, KazooState

    hosts = os.environ.get('AUTOFIXER_KEEPER_HOSTS', 'autofixer-keeper:9181')
    client = KazooClient(hosts=hosts, timeout=10)
    client.start(timeout=6)
    try:
        request = json.loads(sys.stdin.readline())
        lease = acquire(client, **request)
        if not lease:
            print('superseded' if lease is False else '0', flush=True)
            return
        number, path, value = lease
        print(number, flush=True)
        for line in sys.stdin:
            if line.strip() != 'check' or client.state != KazooState.CONNECTED:
                break
            data, status = client.get(path)
            if data != value or status.ephemeralOwner != client.client_id[0]:
                break
            print(number, flush=True)
    finally:
        client.stop()
        client.close()


if __name__ == '__main__':
    main()
