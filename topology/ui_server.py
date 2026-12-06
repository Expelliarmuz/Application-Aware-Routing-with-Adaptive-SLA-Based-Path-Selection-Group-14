"""Web UI back end for the ACN Topic 8 demo. Started by topo.py, runs inside Mininet.

Open http://localhost:8080 in Firefox on the VM.
Only the Python standard library is used (the VM has no internet).

What it does:
  GET  /                  the page (ui/index.html)
  GET  /api/state         everything the page shows, read from logs/ and config/
  POST /api/link          change or reset a core link (same as the linkset command)
  POST /api/config        save requirements.json (classes, limits, mode); the controller
                          re-reads it within 2 s
  POST /api/traffic       start or stop probes and class traffic on the Mininet hosts
"""
import csv, io, json, os, re, subprocess, threading, time
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
LOG_DIR = os.path.join(ROOT, 'logs')
CONFIG = os.path.join(ROOT, 'config', 'requirements.json')
PAGE = os.path.join(ROOT, 'ui', 'index.html')
PORT = 8080
RUN_TIME = 3600                     # traffic started from the UI runs up to 1 hour
PROTECTED = ('A', 'B', 'C')         # the design classes can be edited, not deleted
PROBE_PORTS = (7001, 7002, 7003)


def read_json(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def tail_lines(path, n=1, max_bytes=16384):
    try:
        with open(path, 'rb') as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            data = f.read().decode('utf-8', 'replace')
    except OSError:
        return []
    lines = [l for l in data.splitlines() if l.strip()]
    if size > max_bytes and lines:
        lines = lines[1:]            # first line may be cut
    return lines[-n:]


IPERF_RE = re.compile(r'sec\s+[\d.]+\s+\w?Bytes\s+([\d.]+)\s+([KMG]?)bits/sec\s+(\d+)')


def udp_metrics(name):
    """Last 1-s report of udp_app.py recv for this class (logs/class<name>.csv)."""
    path = os.path.join(LOG_DIR, 'class%s.csv' % name)
    rows = tail_lines(path, 1)
    if not rows or rows[0].startswith('time'):
        return None
    try:
        t, rx, mbps, delay, jitter, lost, ooo, late, total = next(csv.reader(io.StringIO(rows[0])))
        rx, lost = int(rx), int(lost)
        return {'time': float(t), 'mbps': float(mbps), 'delay_ms': float(delay),
                'jitter_ms': float(jitter), 'loss_pct': 100.0 * max(0, lost) / max(1, rx + max(0, lost)),
                'late': int(late), 'total_loss_pct': float(total)}
    except (ValueError, StopIteration):
        return None


def tcp_metrics(name):
    """Last 1-s interval of the iperf3 client for this class (logs/iperf<name>.out)."""
    path = os.path.join(LOG_DIR, 'iperf%s.out' % name)
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return None
    for line in reversed(tail_lines(path, 20)):
        if 'sender' in line or 'receiver' in line:
            return None               # the test has finished
        m = IPERF_RE.search(line)
        if m:
            scale = {'': 1e-6, 'K': 1e-3, 'M': 1.0, 'G': 1e3}[m.group(2)]
            return {'time': mtime, 'mbps': float(m.group(1)) * scale, 'retr': int(m.group(3))}
    return None


def host_of(net, name):
    return net[name] if name in net else None


class Traffic:
    """Starts/stops the probe and class processes on the Mininet hosts."""

    def __init__(self, net):
        self.net = net
        self.procs = {}               # key -> list of Popen
        self.lock = threading.Lock()

    def _popen(self, host, args, out):
        f = open(os.path.join(LOG_DIR, out), 'w')
        return self.net[host].popen(args, stdout=f, stderr=subprocess.STDOUT, cwd=ROOT)

    def alive(self, key):
        return any(p.poll() is None for p in self.procs.get(key, []))

    def start(self, key, cfg):
        with self.lock:
            if self.alive(key):
                return '%s is already running' % key
            os.makedirs(LOG_DIR, exist_ok=True)
            py = ['python3', '-u']
            if key == 'probes':
                procs = [self._popen('h4', py + ['apps/probe.py', 'echo'], 'echo.out')]
                time.sleep(0.3)
                procs.append(self._popen('h1', py + ['apps/probe.py', 'send', '--dst', '10.0.0.4'],
                                         'probe.out'))
            else:
                c = cfg['classes'].get(key)
                if c is None:
                    return 'no class %s' % key
                dst_ip = '10.0.0.%s' % c['dst'][1:]
                port = str(c['port'])
                if c['proto'] == 'tcp':
                    procs = [self._popen(c['dst'], ['iperf3', '-s', '-p', port], 'iperfsrv%s.out' % key)]
                    time.sleep(0.5)
                    procs.append(self._popen(
                        c['src'], ['iperf3', '-c', dst_ip, '-p', port, '--fq-rate', '%gM' % c['demand'],
                                   '-t', str(RUN_TIME), '-i', '1', '--forceflush'],
                        'iperf%s.out' % key))
                else:
                    recv = py + ['apps/udp_app.py', 'recv', '--port', port, '--name', 'class' + key]
                    if c.get('rtt_max'):
                        recv += ['--late-ms', '%g' % c['rtt_max']]
                    procs = [self._popen(c['dst'], recv, 'recv%s.out' % key)]
                    time.sleep(0.3)
                    procs.append(self._popen(
                        c['src'], py + ['apps/udp_app.py', 'send', '--dst', dst_ip, '--port', port,
                                        '--rate', '%g' % c['demand'],
                                        '--size', str(int(c.get('size') or 1000)),
                                        '--time', str(RUN_TIME)],
                        'send%s.out' % key))
            self.procs[key] = procs
            return 'started %s' % key

    def stop(self, key):
        with self.lock:
            procs = self.procs.pop(key, [])
            for p in reversed(procs):          # sender first, then receiver/server
                if p.poll() is None:
                    p.terminate()
            for p in procs:
                try:
                    p.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    p.kill()
            return 'stopped %s' % key if procs else '%s was not started from the UI' % key

    def stop_everything(self):
        for key in list(self.procs):
            self.stop(key)
        # also anything started by hand at the mininet> prompt
        for pattern in ('apps/probe.py', 'apps/udp_app.py', 'iperf3 -c 10.0.0.', 'iperf3 -s -p'):
            subprocess.call(['pkill', '-f', pattern])
        return 'stopped all traffic and probes'

    def status(self):
        return {k: self.alive(k) for k in self.procs}


def validate_config(new, old):
    """Check an edited requirements.json; returns (clean config, error message)."""
    try:
        mode = 'static' if new.get('mode') == 'static' else 'adaptive'
        p = new.get('params', {})
        params = {'violations': int(p['violations']), 'hold_down': float(p['hold_down']),
                  'rtt_margin': float(p['rtt_margin']), 'cap_margin': float(p['cap_margin'])}
        if not (1 <= params['violations'] <= 20 and 0 <= params['hold_down'] <= 600
                and 0.1 <= params['rtt_margin'] <= 1.0 and 1.0 <= params['cap_margin'] <= 5.0):
            return None, 'parameters out of range'
        old_cookies = {n: c['cookie'] for n, c in old.get('classes', {}).items()}
        classes, ports = {}, set()
        for name, c in new['classes'].items():
            if not re.fullmatch(r'[A-Za-z][A-Za-z0-9]{0,7}', name):
                return None, 'class name "%s": use letters/digits, max 8' % name
            proto = c['proto']
            if proto not in ('udp', 'tcp'):
                return None, '%s: protocol must be udp or tcp' % name
            if c['src'] not in ('h1', 'h2', 'h3') or c['dst'] not in ('h4', 'h5', 'h6'):
                return None, '%s: source must be h1-h3 and destination h4-h6' % name
            port = int(c['port'])
            if not 1024 <= port <= 65535 or port in PROBE_PORTS or port in ports:
                return None, '%s: port %d is invalid or already used' % (name, port)
            ports.add(port)
            home = int(c['home'])
            demand = float(c['demand'])
            if home not in (1, 2, 3) or not 0.05 <= demand <= 50:
                return None, '%s: home path 1-3, demand 0.05-50 Mbit/s' % name
            lim = {}
            for k in ('rtt_max', 'loss_max', 'tput_min'):
                v = c.get(k)
                lim[k] = None if v in (None, '') else float(v)
                if lim[k] is not None and lim[k] < 0:
                    return None, '%s: %s cannot be negative' % (name, k)
            if all(v is None for v in lim.values()):
                return None, '%s: set at least one requirement (RTT, loss or throughput)' % name
            prefer = c.get('prefer') if c.get('prefer') in ('rtt', 'loss', 'free') else 'rtt'
            size = c.get('size')
            size = None if proto == 'tcp' else int(size or 1000)
            if size is not None and not 64 <= size <= 1400:
                return None, '%s: packet size 64-1400 bytes' % name
            classes[name] = dict(label=str(c.get('label', ''))[:40], cookie=old_cookies.get(name),
                                 proto=proto, src=c['src'], dst=c['dst'], port=port, home=home,
                                 demand=demand, size=size, prefer=prefer, **lim)
        for name in PROTECTED:
            if name in old.get('classes', {}) and name not in classes:
                return None, 'class %s is part of the design and cannot be deleted' % name
        used = {c['cookie'] for c in classes.values() if c['cookie']}
        for name, c in classes.items():          # new classes get a free cookie 4..16
            if not c['cookie']:
                free = [k for k in range(4, 17) if k not in used]
                if not free:
                    return None, 'too many classes (max 16)'
                c['cookie'] = free[0]
                used.add(free[0])
        return {'mode': mode, 'params': params, 'classes': classes}, None
    except (KeyError, TypeError, ValueError) as e:
        return None, 'invalid value: %s' % e


def write_config(cfg):
    os.makedirs(os.path.dirname(CONFIG), exist_ok=True)
    tmp = CONFIG + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(cfg, f, indent=1)
    os.chmod(tmp, 0o666)
    os.replace(tmp, CONFIG)


def decisions(n=80):
    rows = tail_lines(os.path.join(LOG_DIR, 'decisions.csv'), n, 65536)
    out = []
    for r in csv.reader(rows):
        if len(r) == 6 and r[0] != 'time':
            try:
                out.append({'time': float(r[0]), 'class': r[1], 'event': r[2],
                            'path': r[3], 'new_path': r[4], 'detail': r[5]})
            except ValueError:
                pass
    return out


def make_handler(ctx):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):          # keep the mininet> console quiet
            pass

        def _send(self, code, body, ctype='application/json'):
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(code)
            self.send_header('Content-Type', ctype)
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path in ('/', '/index.html'):
                try:
                    with open(PAGE, 'rb') as f:
                        return self._send(200, f.read(), 'text/html; charset=utf-8')
                except OSError:
                    return self._send(404, b'ui/index.html not found', 'text/plain')
            if self.path == '/api/state':
                return self._send(200, ctx['state']())
            self._send(404, {'error': 'not found'})

        def do_POST(self):
            try:
                n = int(self.headers.get('Content-Length', 0))
                body = json.loads(self.rfile.read(n) or b'{}')
            except ValueError:
                return self._send(400, {'error': 'bad JSON'})
            try:
                if self.path == '/api/link':
                    ok, msg = ctx['link'](body)
                elif self.path == '/api/config':
                    old = read_json(CONFIG) or {}
                    cfg, err = validate_config(body, old)
                    if err:
                        ok, msg = False, err
                    else:
                        write_config(cfg)
                        ok, msg = True, 'saved; the controller applies it within 2 s'
                        print('\n[UI] requirements saved: mode=%s classes=%s' % (
                            cfg['mode'], ','.join(sorted(cfg['classes']))))
                elif self.path == '/api/traffic':
                    ok, msg = ctx['traffic'](body)
                elif self.path == '/api/home':
                    os.makedirs(LOG_DIR, exist_ok=True)
                    with open(os.path.join(LOG_DIR, 'go_home.request'), 'w') as f:
                        f.write('%f\n' % time.time())
                    ok, msg = True, 'all classes go back to their preferred paths within 2 s (new 20 s warm-up)'
                else:
                    return self._send(404, {'error': 'not found'})
            except Exception as e:             # report, never crash the server
                ok, msg = False, 'error: %s' % e
            self._send(200 if ok else 400, {'ok': ok, 'message': msg})
    return Handler


def start(net, link_state, core_links, path_links, apply_link, design):
    """Start the web UI in a background thread. Returns the Traffic manager."""
    traffic = Traffic(net)

    def state():
        cfg = read_json(CONFIG) or {}
        mon = read_json(os.path.join(LOG_DIR, 'monitor_state.json'))
        ada = read_json(os.path.join(LOG_DIR, 'adaptive_state.json'))
        apps = {}
        for name, c in cfg.get('classes', {}).items():
            apps[name] = tcp_metrics(name) if c.get('proto') == 'tcp' else udp_metrics(name)
        return {'time': time.time(), 'config': cfg, 'monitor': mon, 'adaptive': ada,
                'apps': apps, 'links': link_state, 'design': design,
                'core_links': core_links, 'path_links': path_links,
                'decisions': decisions(), 'traffic': traffic.status()}

    def link(body):
        key = body.get('link')
        if body.get('reset') == 'all':
            for k in list(design):
                apply_link(k, dict(design[k]))
            return True, 'all links reset to the design values'
        if key not in link_state:
            return False, 'unknown link %s' % key
        if body.get('reset'):
            return True, apply_link(key, dict(design[key]))
        new = dict(link_state[key])
        bw, delay, loss = float(body['bw']), float(body['delay']), float(body['loss'])
        if not (0.1 <= bw <= 1000 and 0 <= delay <= 2000 and 0 <= loss <= 100):
            return False, 'bw 0.1-1000 Mbit/s, delay 0-2000 ms, loss 0-100 %'
        new.update(bw=bw, delay='%gms' % delay, loss=loss)
        return True, apply_link(key, new)

    def traffic_cmd(body):
        action, what = body.get('action'), body.get('what')
        cfg = read_json(CONFIG) or {}
        if action == 'stop' and what == 'all':
            return True, traffic.stop_everything()
        keys = (['probes'] + sorted(cfg.get('classes', {}))) if what == 'all' else [what]
        msgs = []
        for k in keys:
            msgs.append(traffic.start(k, cfg) if action == 'start' else traffic.stop(k))
        return True, '; '.join(msgs)

    ctx = {'state': state, 'link': link, 'traffic': traffic_cmd}
    server = ThreadingHTTPServer(('0.0.0.0', PORT), make_handler(ctx))
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return traffic
