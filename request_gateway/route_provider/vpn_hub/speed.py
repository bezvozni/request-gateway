"""The Hub's own bandwidth probe of a route: bytes down and up through its upstream.

It measures the path to Cloudflare's speed endpoints, not to any site, and
lives in the Hub because the Hub runs alone in its container (D-131).
"""
import time

import requests

DOWNLOAD_URL = 'https://speed.cloudflare.com/__down'
UPLOAD_URL = 'https://speed.cloudflare.com/__up'


def bandwidth(upstream, download_bytes=2 * 1024 * 1024, upload_bytes=256 * 1024, progress=None):
    if not 65536 <= download_bytes <= 8 * 1024 * 1024 or not 0 <= upload_bytes <= 1024 * 1024:
        raise ValueError('invalid_bandwidth_sample_size')
    result = {'measured_at': time.time(), 'download_mbps': None, 'upload_mbps': None,
        'download_bytes': 0, 'upload_bytes': 0, 'download_seconds': None, 'upload_seconds': None,
        'error': None, 'source': 'speed.cloudflare.com', 'method': 'bounded_sample_including_request_overhead'}
    try:
        with requests.Session() as session:
            session.trust_env = False
            session.proxies = {scheme: upstream for scheme in ('http', 'https')}
            if progress:
                progress('Скачивание')
            started = time.perf_counter()
            with session.get(DOWNLOAD_URL, params={'bytes': download_bytes, 'nonce': time.time_ns()},
                    headers={'Cache-Control': 'no-cache', 'Accept-Encoding': 'identity'},
                    stream=True, timeout=(8, 12)) as response:
                response.raise_for_status()
                for chunk in response.iter_content(65536):
                    result['download_bytes'] += len(chunk)
                    if result['download_bytes'] > download_bytes or time.perf_counter() - started > 25:
                        raise TimeoutError('bandwidth_sample_limit')
            elapsed = time.perf_counter() - started
            result['download_seconds'] = round(elapsed, 3)
            if result['download_bytes'] != download_bytes:
                raise ValueError('incomplete_bandwidth_sample')
            result['download_mbps'] = round(result['download_bytes'] * 8 / elapsed / 1_000_000, 3)
            if upload_bytes:
                if progress:
                    progress('Отдача')
                started = time.perf_counter()
                response = session.post(UPLOAD_URL, data=bytes(upload_bytes),
                    headers={'Content-Type': 'application/octet-stream'}, timeout=(8, 12), stream=True)
                with response:
                    response.raise_for_status()
                    result['upload_bytes'] = upload_bytes
                elapsed = time.perf_counter() - started
                result['upload_seconds'] = round(elapsed, 3)
                result['upload_mbps'] = round(upload_bytes * 8 / elapsed / 1_000_000, 3)
    except Exception as exc:
        result['error'] = type(exc).__name__
    return result
