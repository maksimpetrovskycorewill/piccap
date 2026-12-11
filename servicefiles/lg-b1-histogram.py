#!/usr/bin/python2.7
"""Feed calibrated LG B1 zone statistics to Hyperion."""

import errno
import json
import os
import select
import signal
import socket
import subprocess
import sys
import time


ORIGIN = 'LG B1 OLED zones'
DESKTOP_APPS = frozenset(('org.slopos.launcher', 'com.webos.app.screensaver',
                          'org.rchalaaa.webos.custom-screensaver'))
KERNEL_RELEASE = '4.4.84-899.kcl4tv.22'
HISTOGRAM_PATH = '/proc/lg_b1_histogram'
EDGE_LUMA_PATH = '/proc/lg_b1_edge_luma'
MODULE_PATH = '/var/lib/webosbrew/piccap/lg_b1_histogram.ko'
SAMPLE_INTERVAL = 0.017
LUMA_INTERVAL = 0.030
MIN_SEND_INTERVAL = 0.040
KEEPALIVE_INTERVAL = 0.40
PRIORITY_DURATION_MS = 1400
MAX_SOURCE_GAP = 1.50
UNAVAILABLE = 78
COLUMNS = 8
ROWS = 4
# The reported geometry is for the next pass. These permutations were
# measured using separate masks for each row and column of the screen.
PASS_ZONES = {
    '0,1920,540,1080,480,540': (0, 1, 2, 3, 24, 25, 26, 27,
                                4, 5, 6, 7, 28, 29, 30, 31),
    '0,1920,0,1620,480,540': (8, 9, 10, 11, 16, 17, 18, 19,
                              12, 13, 14, 15, 20, 21, 22, 23),
}
EDGE_COUNTS = {'top': 64, 'bottom': 64, 'left': 36, 'right': 36}
# Fitted against 24 SDR patches and checked against eight separate patches.
RGB_CHROMA = ((-0.0003714, 0.0056076),
              (-0.0025612, -0.0044354),
              (0.0075839, 0.0001075))


def select_axis(position, cells):
    p = max(0, min(cells - 1, position * cells - 0.5))
    start = int(p)
    return start, min(start + 1, cells - 1), p - start


def led_weights(led):
    left, right, x = select_axis((led['hmin'] + led['hmax']) / 2, COLUMNS)
    top, bottom, y = select_axis((led['vmin'] + led['vmax']) / 2, ROWS)
    return ((top * COLUMNS + left, (1 - x) * (1 - y)),
            (top * COLUMNS + right, x * (1 - y)),
            (bottom * COLUMNS + left, (1 - x) * y),
            (bottom * COLUMNS + right, x * y))


def led_layout(led):
    x = (led['hmin'] + led['hmax']) / 2
    y = (led['vmin'] + led['vmax']) / 2
    _, edge, position = min((y, 'top', x), (1 - y, 'bottom', x),
                            (x, 'left', y), (1 - x, 'right', y))
    weights = tuple((zone, weight) for zone, weight in led_weights(led) if weight)
    return weights, edge, select_axis(position, EDGE_COUNTS[edge])


def read_pass():
    with open(HISTOGRAM_PATH) as stats:
        fields = dict(field.split('=', 1) for field in stats.readline().split() if '=' in field)
        area = fields.get('area')
        # Phase zero gave the most consistent histogram-to-geometry match.
        if area not in PASS_ZONES or fields.get('phase') != '0':
            return None
        rows = [list(map(int, line.split())) for line in stats]
    if len(rows) != 16 or any(len(row) != 7 or row[0] != i or min(row[4:]) == 0
                              for i, row in enumerate(rows)):
        raise IOError(errno.EAGAIN, 'Incomplete zone histogram')
    return area, tuple(tuple(row[1:4]) for row in rows)


def zone_color(y, u, v):
    if y < 2:
        return (0.0, 0.0, 0.0)
    neutral = 0.004 * (y + min(15, y * 0.32))
    rgb = [max(0, neutral + ku * (u - 132) + kv * (v - 132))
           for ku, kv in RGB_CHROMA]
    # Keep the existing brightness curve while preserving the fitted hue.
    gain = min(1.0 / max(rgb), min(1, 0.00424 * y) ** 0.78 / neutral)
    return tuple(255 * value * gain for value in rgb)


def read_edge_luma():
    try:
        with open(EDGE_LUMA_PATH) as stats:
            bands = dict((line[0], tuple(map(int, line[1:])))
                         for line in (row.split() for row in stats) if line)
    except IOError as error:
        if error.errno in (errno.ENOENT, errno.EAGAIN):
            return None
        raise
    if any(len(bands.get(edge, ())) != count for edge, count in EDGE_COUNTS.items()):
        return None
    return bands


def interpolate(values, weights):
    left, right, fraction = weights
    return values[left] * (1 - fraction) + values[right] * fraction


def led_colors(passes, layout, luma):
    grid = [None] * (COLUMNS * ROWS)
    zone_luma = [0] * (COLUMNS * ROWS)
    for area, (_, samples) in passes.items():
        for zone, sample in zip(PASS_ZONES[area], samples):
            grid[zone] = zone_color(*sample)
            zone_luma[zone] = sample[0]
    colors = []
    for weights, edge, detail in layout:
        red = green = blue = coarse = 0.0
        for zone, weight in weights:
            r, g, b = grid[zone]
            red += r * weight
            green += g * weight
            blue += b * weight
            coarse += zone_luma[zone] * weight
        gain = 1.0
        if luma:
            fine = interpolate(luma[edge], detail)
            # The two measurements use the same Y scale. Fine luma can follow
            # a scene change before the corresponding chroma pass arrives.
            gain = min(1.7, ((fine + 8) / (coarse + 8)) ** 0.78)
        peak = max(red, green, blue)
        if peak * gain > 255:
            gain = 255 / peak
        colors.append((int(red * gain + 0.5), int(green * gain + 0.5), int(blue * gain + 0.5)))
    return colors


def rpc(connection, replies, message):
    connection.sendall((json.dumps(message, separators=(',', ':')) + '\n').encode('ascii'))
    response = json.loads(replies.readline())
    if not response.get('success'):
        raise IOError(response.get('error', 'Hyperion rejected the request'))
    return response


def read_event(subscription):
    line = subscription.stdout.readline()
    if not line:
        raise IOError('Luna subscription ended')
    return json.loads(line)


def playback_paused(event, app_id):
    if not event.get('returnValue') or 'foregroundAppInfo' not in event:
        return None
    states = [app.get('playState') for app in event['foregroundAppInfo']
              if app.get('appId') == app_id and app.get('type') == 'media']
    if 'playing' in states:
        return False
    if states and all(state == 'paused' for state in states):
        return True
    return None


def subscribe(uri):
    return subprocess.Popen(['luna-send', '-i', uri, '{"subscribe":true}'],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0)


def close_subscription(subscription):
    if subscription.poll() is None:
        subscription.terminate()
    subscription.wait()


def passes_fresh(passes, now):
    return len(passes) == len(PASS_ZONES) and all(
        now - when <= MAX_SOURCE_GAP for when, _ in passes.values())


def stream(host, port, instance, priority, app_id):
    desktop = app_id in DESKTOP_APPS
    media = None if desktop else subscribe('luna://com.webos.media/getForegroundAppInfo')
    connection = None
    replies = None
    sent = False
    try:
        connection = socket.create_connection((host, port), 1)
        connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        replies = connection.makefile('rb')
        rpc(connection, replies, {'command': 'authorize', 'subcommand': 'login',
                                  'password': os.environ.get('HYPERION_PASSWORD', 'hyperion')})
        rpc(connection, replies, {'command': 'instance', 'subcommand': 'switchTo',
                                  'instance': instance})
        info = rpc(connection, replies, {'command': 'serverinfo'})['info']
        if any(p['priority'] == priority and p.get('active') for p in info['priorities']):
            raise IOError('Histogram priority is already in use')
        layout = [led_layout(led) for led in info['leds']]
        paused = False
        colors = None
        passes = {}
        luma = None
        pending = False
        next_sample = next_luma = 0
        last_sent = last_luma = 0
        watched = [media.stdout] if media is not None else []
        while True:
            now = time.time()
            next_send = last_sent + MIN_SEND_INTERVAL
            if not paused or colors is None:
                wake_at = min(next_sample, next_luma)
                if passes_fresh(passes, now):
                    if pending:
                        wake_at = min(wake_at, next_send)
                    if colors is not None:
                        wake_at = min(wake_at, last_sent + KEEPALIVE_INTERVAL)
            else:
                wake_at = last_sent + KEEPALIVE_INTERVAL
            ready, _, _ = select.select(watched, [], [], max(0, wake_at - now))
            if media is not None and media.stdout in ready:
                try:
                    state_paused = playback_paused(read_event(media), app_id)
                except (IOError, ValueError):
                    watched.remove(media.stdout)
                    state_paused = None
                if state_paused is not None and state_paused != paused:
                    paused = state_paused
                    print('LG B1 zone sync %s' % ('holding paused colors' if paused else 'resumed'))
            now = time.time()
            sampling = not paused or colors is None
            if sampling and now >= next_sample:
                next_sample = now + SAMPLE_INTERVAL
                try:
                    sample = read_pass()
                    if sample is not None:
                        area, values = sample
                        pending = pending or passes.get(area, (None, None))[1] != values
                        passes[area] = (now, values)
                except IOError as error:
                    if error.errno != errno.EAGAIN:
                        raise
            if sampling and now >= next_luma:
                next_luma = now + LUMA_INTERVAL
                measured_luma = read_edge_luma()
                if measured_luma is not None:
                    pending = pending or luma != measured_luma
                    luma = measured_luma
                    last_luma = now
                elif luma is not None and now - last_luma > MAX_SOURCE_GAP:
                    luma = None
                    pending = True
            now = time.time()
            if now < next_send:
                continue
            if sampling and not passes_fresh(passes, now):
                continue
            updated = None
            if sampling and pending:
                updated = led_colors(passes, layout, luma)
                pending = False
            if desktop and updated is not None and not any(any(rgb) for rgb in updated):
                if sent:
                    rpc(connection, replies, {'command': 'clear', 'instance': [instance],
                                              'priority': priority})
                    sent = False
                colors = None
                continue
            if updated is None or updated == colors:
                if colors is None or now - last_sent < KEEPALIVE_INTERVAL:
                    continue
            else:
                colors = updated
            last_sent = time.time()
            rpc(connection, replies, {'command': 'color', 'instance': [instance],
                                      'origin': ORIGIN, 'priority': priority,
                                      'duration': PRIORITY_DURATION_MS,
                                      'color': [value for color in colors for value in color]})
            if not sent:
                print('LG B1 zone sync for %s on %d LEDs from %d color zones%s' %
                      (app_id, len(colors), COLUMNS * ROWS, ' with edge luma' if luma else ''))
                sent = True
    finally:
        if sent:
            try:
                rpc(connection, replies, {'command': 'clear', 'instance': [instance],
                                          'priority': priority})
            except (IOError, ValueError):
                pass  # The last update expires on Hyperion.
        if replies is not None:
            replies.close()
        if connection is not None:
            connection.close()
        if media is not None:
            close_subscription(media)


def run(host, port, instance, priority, app_id):
    if os.uname()[2] != KERNEL_RELEASE:
        sys.stderr.write('LG B1 histogram module requires kernel ' + KERNEL_RELEASE + '\n')
        return UNAVAILABLE
    if not os.path.isfile(MODULE_PATH):
        sys.stderr.write('Install the matching LG B1 histogram module at ' + MODULE_PATH + '\n')
        return UNAVAILABLE
    if os.path.exists(HISTOGRAM_PATH):
        raise IOError('Histogram module is already in use')
    loader = None
    try:
        loader = subprocess.Popen(['/sbin/insmod', MODULE_PATH])
        if loader.wait() != 0:
            raise IOError('Could not load the LG B1 histogram module')
        stream(host, port, instance, priority, app_id)
    finally:
        if loader is not None and loader.wait() == 0:
            subprocess.check_call(['/sbin/rmmod', 'lg_b1_histogram'])


def stop(_signum, _frame):
    sys.exit(0)


if __name__ == '__main__':
    signal.signal(signal.SIGTERM, stop)
    if len(sys.argv) != 6:
        sys.exit('Usage: lg-b1-histogram.py HOST PORT INSTANCE PRIORITY APP_ID')
    host, port, instance, priority, app_id = sys.argv[1:]
    sys.exit(run(host, int(port), int(instance), int(priority), app_id))
