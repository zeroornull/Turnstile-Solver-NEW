"""Diagnostic client for the local/remote solver.

Never prints tokens: only lengths / method / error payloads.
Usage: python tests/probe.py <base_url> [count] [concurrency] [url]
"""
import concurrent.futures
import json
import sys
import time
import urllib.parse
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else 'http://127.0.0.1:15072'
COUNT = int(sys.argv[2]) if len(sys.argv) > 2 else 1
CONC = int(sys.argv[3]) if len(sys.argv) > 3 else 1
SITE = sys.argv[4] if len(sys.argv) > 4 else 'https://api.2020111.xyz'


def http_json(url, timeout=60):
    req = urllib.request.Request(url, headers={'Accept': 'application/json'})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, json.loads(r.read().decode())


def sitekey_for(site_url):
    # live sitekey from the site's /api/status (never hardcode)
    req = urllib.request.Request(site_url.rstrip('/') + '/api/status',
                                 headers={'User-Agent': 'Mozilla/5.0', 'Accept': 'application/json'})
    with urllib.request.urlopen(req, timeout=20) as r:
        data = json.loads(r.read().decode())
    return data['data']['turnstile_site_key']


def run_one(i, url, sitekey):
    t0 = time.time()
    q = urllib.parse.urlencode({'url': url, 'sitekey': sitekey})
    st, body = http_json(f'{BASE}/turnstile?{q}')
    tid = body.get('taskId') or body.get('task_id') or body.get('id')
    if not tid:
        return {'i': i, 'ok': False, 'err': f'no taskId: {body}', 'elapsed': round(time.time() - t0, 1)}
    last = None
    while time.time() - t0 < 120:
        try:
            st, body = http_json(f'{BASE}/result?id={tid}')
        except Exception as e:
            last = {'http_error': str(e)}
            time.sleep(1)
            continue
        last = body
        sol = (body.get('solution') or {})
        tok = sol.get('token')
        if tok:
            return {'i': i, 'ok': True, 'token_len': len(tok), 'method': sol.get('method', ''),
                    'elapsed': round(time.time() - t0, 1)}
        if body.get('errorId') not in (0, None) or body.get('status') in ('error', 'fail'):
            break
        time.sleep(1)
    return {'i': i, 'ok': False, 'err': json.dumps(last)[:400], 'elapsed': round(time.time() - t0, 1)}


def main():
    sitekey = sitekey_for(SITE)
    print(f'base={BASE} site={SITE} key={sitekey} count={COUNT} conc={CONC}', flush=True)
    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, CONC)) as ex:
        futs = [ex.submit(run_one, i, SITE, sitekey) for i in range(COUNT)]
        for f in concurrent.futures.as_completed(futs):
            r = f.result()
            results.append(r)
            print(json.dumps(r), flush=True)
    ok = sum(1 for r in results if r['ok'])
    print(f'SUMMARY ok={ok}/{len(results)}')


if __name__ == '__main__':
    main()
