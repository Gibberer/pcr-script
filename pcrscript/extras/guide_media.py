"""Bounded public video retrieval with atomic publication and decode checks."""
from __future__ import annotations

import json
import multiprocessing
from pathlib import Path
import re
import time
from uuid import uuid4

import cv2 as cv
import requests
from urllib3.exceptions import HTTPError


def media_chunks(response):
    """Check deadlines after each socket read, even on a trickling CDN."""
    read = getattr(getattr(response, 'raw', None), 'read1', None)
    if not callable(read):
        # Alternate HTTP clients must also yield before a large buffer fills.
        yield from response.iter_content(1)
        return
    try:
        while chunk := read(8192, decode_content=False):
            yield chunk
    except HTTPError:
        raise requests.ConnectionError('媒体连接中断') from None


SLOW_RANGE_SECONDS = 4.0  # 1 MiB slower than this (<256 KiB/s) changes mirror.


class _SlowRange(Exception):
    pass


def _transfer(url, headers, temporary, timeout, max_bytes, http=requests, check=lambda: None):
    """Download in verified 1 MiB ranges. ``url`` may list mirrors of the
    same file: a failed or trickling range is retried from its start on the
    next mirror, keeping the bytes already written (2026-12-09: one mirror
    held a download near 145 KiB/s while the others gave 4 MiB/s)."""
    urls = [url] if isinstance(url, str) else [u for u in url if u]
    if not urls:
        raise ValueError('没有可用的视频地址')
    current = 0
    failures = 0
    slow = 0  # Once every mirror was slow, the network itself is: keep going.
    size = 0
    total = None
    block = 1024**2
    # Some public CDNs slow long responses dramatically. Small verified byte
    # ranges keep progress bounded; servers ignoring Range retain full reads.
    with Path(temporary).open('wb') as output:
        while True:
            check()
            before = size
            try:
                done = _transfer_range(http, urls[current], headers, output, size, block, total,
                                       timeout, max_bytes, check, len(urls) > 1 and slow < len(urls))
            except (requests.RequestException, _SlowRange) as error:
                if isinstance(error, _SlowRange):
                    slow += 1
                else:
                    failures += 1
                    if len(urls) == 1 or failures > 3*len(urls):
                        raise
                output.seek(before)
                output.truncate()
                size = before
                current = (current+1) % len(urls)
                continue
            size, total, finished = done
            if finished:
                return size


def _transfer_range(http, url, headers, output, size, block, total, timeout, max_bytes, check, can_switch):
    started = time.monotonic()
    requested_end = size+block-1
    request_headers = dict(headers, Range=f'bytes={size}-{requested_end}')
    with http.get(url, headers=request_headers, timeout=(min(timeout, 15), timeout), stream=True) as response:
        response.raise_for_status()
        partial = getattr(response, 'status_code', 200) == 206
        length = int(response.headers.get('Content-Length', 0))
        expected = length
        if partial:
            span = re.fullmatch(r'bytes (\d+)-(\d+)/(\d+)', response.headers.get('Content-Range', ''))
            if not span:
                raise ValueError('视频分段范围未知')
            first, last, count = map(int, span.groups())
            if (first != size or not first <= last <= requested_end or last >= count
                    or total is not None and count != total):
                raise ValueError('视频分段范围或总长度不一致')
            total = count
            expected = last-first+1
            if length and length != expected:
                raise ValueError('视频分段长度不一致')
        elif size:
            raise ValueError('视频后续分段未获范围响应')
        else:
            total = length or None
        if (total or expected) > max_bytes:
            raise ValueError('视频超出下载大小限制')
        before = size
        for chunk in media_chunks(response):
            check()
            size += len(chunk)
            if size > max_bytes:
                raise ValueError('视频超出下载大小限制')
            if expected and size-before > expected:
                raise ValueError('视频分段超出声明长度')
            output.write(chunk)
            if can_switch and partial and time.monotonic()-started > SLOW_RANGE_SECONDS:
                raise _SlowRange()
        if expected and size-before != expected:
            raise ValueError('视频下载不完整')
        return size, total, not partial or size == total


def _transfer_worker(connection, url, headers, temporary, timeout, max_bytes):
    """A media-only worker: never imports configuration or controls a device."""
    try:
        with requests.Session() as client:
            connection.send(dict(size=_transfer(url, headers, temporary, timeout, max_bytes,http=client)))
    except Exception as error:
        # Signed playback URLs must not escape into logs or tracebacks.
        connection.send(dict(error='ValueError:'+str(error) if type(error) is ValueError
                             else type(error).__name__))
    finally:
        connection.close()


def bounded_transfer(url, headers, temporary, timeout, max_bytes, deadline, idle_limit, check):
    """Bound TLS reads too: a partial TLS record can outlive socket timeouts."""
    context = multiprocessing.get_context('spawn')
    receive, send = context.Pipe(duplex=False)
    worker = context.Process(target=_transfer_worker,
                             args=(send, url, headers, str(temporary), timeout, max_bytes), daemon=True)
    progress_size, progress_at = 0, time.monotonic()
    try:
        worker.start()
        send.close()
        while worker.is_alive():
            check()
            now = time.monotonic()
            size = temporary.stat().st_size if temporary.exists() else 0
            if size-progress_size >= 65536:
                progress_size, progress_at = size, now
            if now > deadline:
                raise ValueError('视频下载达到时间边界')
            if now-progress_at > idle_limit:
                raise ValueError('视频下载长时间无有效进展')
            worker.join(.1)
        if not receive.poll():
            raise ValueError('媒体下载进程未返回结果')
        result = receive.recv()
        if 'error' in result:
            raise ValueError('媒体传输失败：'+result['error'])
        return result['size']
    finally:
        if worker.pid is not None:
            if worker.is_alive():
                worker.terminate()
            worker.join(timeout=5)
            worker.close()
        receive.close()
        send.close()


def video_info(path: Path) -> dict:
    capture = cv.VideoCapture(str(path))
    try:
        fps = capture.get(cv.CAP_PROP_FPS)
        frames = capture.get(cv.CAP_PROP_FRAME_COUNT)
        ok, _ = capture.read()
        if not ok or fps <= 0 or frames < 1:
            raise ValueError('视频无法解码')
        return dict(width=int(capture.get(cv.CAP_PROP_FRAME_WIDTH)),
                    height=int(capture.get(cv.CAP_PROP_FRAME_HEIGHT)), duration=frames/fps)
    finally:
        capture.release()


def fetch_video(api, bvid: str, page: dict, directory: Path, *, http=requests,
                timeout: float = 20, max_bytes: int = 250*1024**2,
                max_seconds: float = 180, check=lambda: None, refresh=False, preferred_quality=64,
                minimum_quality=16) -> tuple[Path, dict]:
    if type(refresh) is not bool:
        raise ValueError('refresh必须为布尔值')
    if type(preferred_quality) is not int or preferred_quality not in (16, 32, 64):
        raise ValueError('preferred_quality必须为16、32或64')
    if type(minimum_quality) is not int or minimum_quality not in (16, 32, 64) or minimum_quality > preferred_quality:
        raise ValueError('minimum_quality必须为不高于preferred_quality的16、32或64')
    minimum_height = {16: 0, 32: 480, 64: 720}[minimum_quality]
    minimum_long = {16: 0, 32: 854, 64: 1280}[minimum_quality]
    dimensions = page.get('dimension') or {}
    source_edges = sorted((dimensions.get('width', 0), dimensions.get('height', 0)))
    if all(type(edge) in (int, float) and edge > 0 for edge in source_edges):
        minimum_height = min(minimum_height, int(minimum_long*source_edges[0]/source_edges[1]))
    def enough_resolution(info):
        if minimum_quality == 16:
            return True
        short, long = sorted((info.get('width', 0), info.get('height', 0)))
        # Bilibili limits the long edge for wide recordings. A 1280x590
        # 720p stream is valid for an original 2344x1080 recording, while a
        # 640x295 downgrade is not. Rotation does not change these bounds.
        return short >= minimum_height-2 and long >= minimum_long-2
    directory = Path(directory)/bvid
    directory.mkdir(parents=True, exist_ok=True)
    cid = int(page['cid'])
    path = directory/f'{cid}.mp4'
    expected = float(page.get('duration', 0))
    if path.exists() and not refresh:
        try:
            info = video_info(path)
            if enough_resolution(info) and (expected <= 0 or abs(info['duration']-expected) < max(3, expected*.03)):
                return path, dict(info, cache_hit=True)
        except ValueError:
            pass
    # Never forward local browser/login cookies to video CDNs.
    headers = {'Referer': f'https://www.bilibili.com/video/{bvid}/',
               'User-Agent': api.headers.get('User-Agent', 'Mozilla/5.0'),
               'Accept-Encoding': 'identity'}
    started = time.monotonic()
    errors = []
    # One final metadata refresh can replace an immediately failed signed
    # endpoint. It shares the original deadline, retaining a healthy stream.
    qualities = ((64, .25), (32, .5), (16, 1), (16, 1)) if preferred_quality == 64 else (
        ((32, .5), (16, 1), (16, 1)) if preferred_quality == 32 else ((16, 1), (16, 1)))
    if minimum_quality > 16:
        # Required text detail must not be traded away at an intermediate
        # quality deadline. All endpoints still share the total time bound.
        qualities = tuple((q, 1) for q in (preferred_quality, minimum_quality, minimum_quality))
    for requested_quality, fraction in qualities:
        check()
        if time.monotonic()-started >= max_seconds:
            break
        play = api.getVideoPlay(cid=cid, bvid=bvid, qn=requested_quality)
        data = play.get('data', {})
        media = data.get('durl', [])
        if play.get('code') != 0 or len(media) != 1:
            errors.append('公开播放信息不可用或视频分段格式暂不支持')
            continue
        if minimum_quality > 16 and (type(data.get('quality')) is not int or data['quality'] < minimum_quality):
            errors.append('公开媒体清晰度低于要求')
            continue
        # Reserve part of the bounded download window for a smaller stream
        # when every high-quality CDN endpoint fails mid-transfer.
        phase_end = started + max_seconds * fraction
        mirrors = [u for u in ([media[0].get('url')]+media[0].get('backup_url', []))[:3] if u]
        for start, url in enumerate(mirrors):
            check()
            # Each attempt starts a separate process; one begun in the last
            # moments of a phase cannot finish and only overruns the deadline.
            if not url or phase_end-time.monotonic() < min(1, max_seconds*.1):
                continue
            temporary = path.with_suffix('.'+uuid4().hex+'.part')
            try:
                # Leave a CDN that sends only a trickle before it consumes the
                # whole multi-video search window.
                idle_limit = min(60, max_seconds*.4)
                # Every attempt carries all mirrors, starting from its own.
                rotated = mirrors[start:]+mirrors[:start]
                if http is requests:
                    size = bounded_transfer(rotated, headers, temporary, timeout, max_bytes, phase_end, idle_limit, check)
                else:
                    # Retain custom clients used by synthetic fixtures.
                    progress_size, progress_at = 0, time.monotonic()
                    def transfer_check():
                        nonlocal progress_size, progress_at
                        check()
                        now = time.monotonic()
                        current_size = temporary.stat().st_size if temporary.exists() else 0
                        if current_size-progress_size >= 65536:
                            progress_size, progress_at = current_size, now
                        elif now-progress_at > idle_limit:
                            raise ValueError('视频下载长时间无有效进展')
                        if now > phase_end:
                            raise ValueError('视频下载达到时间边界')
                    size = _transfer(rotated, headers, temporary, timeout, max_bytes, http=http, check=transfer_check)
                info = video_info(temporary)
                if not enough_resolution(info):
                    raise ValueError('解码媒体分辨率低于要求')
                if expected > 0 and abs(info['duration']-expected) >= max(3, expected*.03):
                    raise ValueError('解码视频时长与来源不符')
                temporary.replace(path)
                report = dict(info, cache_hit=False, cid=cid, bvid=bvid, fetched_at=time.time(),
                              bytes=size, quality=data.get('quality'))
                path.with_suffix('.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
                return path, report
            except (requests.RequestException, ValueError, OSError) as error:
                # Network exceptions can contain signed CDN URLs, so keep
                # only their class names in persisted diagnostics.
                errors.append('ValueError:'+str(error) if type(error) is ValueError
                              else type(error).__name__)
            finally:
                temporary.unlink(missing_ok=True)
    raise RuntimeError('视频下载未完成：'+','.join(errors))
