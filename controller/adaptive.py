"""ACN Topic 8 adaptive SLA-aware rerouting (OS-Ken, OpenFlow 1.3). Design 5.3 and 6.2.

Runs with the other two apps:   osken-manager base_routes.py monitor.py adaptive.py
Static mode (Test 5, logs violations but never reroutes):
                                ACN_MODE=static osken-manager base_routes.py monitor.py adaptive.py
Every 2 s, for each active class:
  1. compare its current path with its requirements (from monitor.py measurements)
  2. count consecutive violations (a clean observation resets the count)
  3. after 3 in a row, evaluate the other paths; a path is feasible if
       RTT <= 0.8 x limit, loss <= limit, free capacity >= 1.2 x class demand
  4. pick the best feasible path (prefer: rtt = lowest RTT, free = most free capacity,
     loss = lowest loss)
  5. MODIFY_STRICT the class rules on S1 and S8, send a barrier, log the decision
  6. hold the class on its new path for 30 s
If no alternative is feasible, the class stays where it is and the violation is logged.

Requirements, thresholds and the mode live in ../config/requirements.json (edited
from the web UI). The file is re-read when it changes, so edits apply within 2 s:
  - changed limits are used from the next check on
  - a new class gets its rules installed on S1/S8 (home path); a deleted class loses them
  - "mode" switches between adaptive and static (ACN_MODE only sets the mode at start)
Decisions: logs/decisions.csv     Live state for the UI: logs/adaptive_state.json
"""
import csv, json, os, time
from collections import deque
from os_ken.base import app_manager
from os_ken.controller import ofp_event
from os_ken.controller.handler import CONFIG_DISPATCHER, MAIN_DISPATCHER, set_ev_cls
from os_ken.ofproto import ofproto_v1_3
from os_ken.lib import hub

INTERVAL = 2.0
WARMUP = 20.0            # no decisions until the loss windows are filled
B_WINDOW = 5             # throughput classes averaged over 5 x 2 s = 10 s
BUSY = 0.9               # path counts as congested at >= 90% of its capacity
LOSSY = 1.0              # ... or with probe loss >= 1%
PATH_PORT = {1: 4, 2: 5, 3: 6}          # S1/S8 port towards Path 1/2/3
HERE = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(HERE, '..', 'logs')
CONFIG = os.path.join(HERE, '..', 'config', 'requirements.json')
HOME_FILE = os.path.join(LOG_DIR, 'go_home.request')   # touched by the UI's Reset all / Stop everything

# defaults (design Table 5), used if requirements.json is missing or invalid
DEFAULT_CONFIG = {
    'mode': 'adaptive',
    'params': dict(violations=3, hold_down=30.0, rtt_margin=0.8, cap_margin=1.2),
    'classes': {
        'A': dict(cookie=1, proto='udp', src='h1', dst='h4', port=5001, home=1, demand=2.0,
                  rtt_max=50.0, loss_max=4.0, tput_min=None, prefer='rtt'),
        'B': dict(cookie=2, proto='tcp', src='h2', dst='h5', port=5201, home=2, demand=10.0,
                  rtt_max=None, loss_max=None, tput_min=8.0, prefer='free'),
        'C': dict(cookie=3, proto='udp', src='h3', dst='h6', port=5002, home=3, demand=1.0,
                  rtt_max=80.0, loss_max=1.0, tput_min=None, prefer='loss'),
    },
}


def num(v):
    return None if v in (None, '') else float(v)


def parse_config(cfg):
    """requirements.json contents -> (mode, params, classes). Raises on bad input."""
    params = dict(DEFAULT_CONFIG['params'])
    params.update({k: float(v) for k, v in cfg.get('params', {}).items() if k in params})
    params['violations'] = int(params['violations'])
    classes = {}
    for name, c in cfg['classes'].items():
        classes[name] = dict(
            cookie=int(c['cookie']), proto=6 if c['proto'] == 'tcp' else 17,
            src='10.0.0.%d' % int(c['src'][1:]), dst='10.0.0.%d' % int(c['dst'][1:]),
            port=int(c['port']), home=int(c['home']), demand=float(c['demand']),
            rtt_max=num(c.get('rtt_max')), loss_max=num(c.get('loss_max')),
            tput_min=num(c.get('tput_min')), prefer=c.get('prefer') or 'rtt')
    mode = 'static' if cfg.get('mode') == 'static' else 'adaptive'
    return mode, params, classes


class Adaptive(app_manager.OSKenApp):
    OFP_VERSIONS = [ofproto_v1_3.OFP_VERSION]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.monitor = None
        self.cfg_mtime = None
        self.mode, self.params, self.classes = parse_config(DEFAULT_CONFIG)
        self._load_config(initial=True)
        env_mode = os.environ.get('ACN_MODE')
        if env_mode:                                     # command line wins at start
            self.mode = 'static' if env_mode == 'static' else 'adaptive'
        self.path = {c: v['home'] for c, v in self.classes.items()}
        self.count = {c: 0 for c in self.classes}
        self.hold_until = {c: 0.0 for c in self.classes}
        self.active_since = {c: None for c in self.classes}   # when each class started sending
        self.rates = {c: deque(maxlen=B_WINDOW) for c in self.classes}
        self.reason = {c: '' for c in self.classes}
        self.first_data = None
        self.last_links = None
        self.pending = {}           # barrier xid -> (class, time sent)
        try:                        # ignore a request left over from an earlier run
            self.home_mtime = os.path.getmtime(HOME_FILE)
        except OSError:
            self.home_mtime = None
        os.makedirs(LOG_DIR, exist_ok=True)
        self.f = open(os.path.join(LOG_DIR, 'decisions.csv'), 'w', newline='')
        self.w = csv.writer(self.f)
        self.w.writerow(['time', 'class', 'event', 'path', 'new_path', 'detail'])
        self.logger.info('adaptive app started in %s mode', self.mode.upper())
        hub.spawn(self._loop)

    def log(self, cls, event, path, new_path, detail):
        self.w.writerow([round(time.time(), 3), cls, event, path, new_path, detail])
        self.f.flush()

    # ---------- requirements file ----------
    def _load_config(self, initial=False):
        """Re-read requirements.json if it changed since the last read."""
        try:
            mtime = os.path.getmtime(CONFIG)
        except OSError:
            return
        if mtime == self.cfg_mtime:
            return
        self.cfg_mtime = mtime
        try:
            with open(CONFIG) as f:
                mode, params, classes = parse_config(json.load(f))
        except (OSError, ValueError, KeyError, TypeError) as e:
            self.logger.error('requirements.json not applied (%s); keeping the old values', e)
            return
        old = self.classes
        self.mode, self.params, self.classes = mode, params, classes
        if initial:
            return
        for c in classes:
            if c not in old:
                self._class_added(c)
            elif any(old[c][k] != classes[c][k] for k in ('proto', 'src', 'dst', 'port', 'cookie')):
                self._delete_rules(c, old[c])
                self._class_added(c)
        for c in old:
            if c not in classes:
                self._delete_rules(c, old[c])
                for d in (self.path, self.count, self.hold_until, self.active_since,
                          self.rates, self.reason):
                    d.pop(c, None)
                self.log(c, 'class_deleted', '', '', 'removed in requirements.json')
        self.logger.info('requirements.json applied: mode %s, classes %s, params %s',
                         mode.upper(), ','.join(sorted(classes)), params)
        self.log('-', 'config', '', '', 'mode %s; %s' % (mode, '; '.join(
            '%s rtt<=%s loss<=%s tput>=%s demand=%g' % (
                c, v['rtt_max'], v['loss_max'], v['tput_min'], v['demand'])
            for c, v in sorted(classes.items()))))

    def _class_added(self, c):
        req = self.classes[c]
        self.path[c] = req['home']
        self.count[c] = 0
        self.hold_until[c] = 0.0
        self.active_since[c] = None
        self.rates[c] = deque(maxlen=B_WINDOW)
        self.reason[c] = ''
        self._install(c, req, req['home'], add=True)
        self.log(c, 'class_added', '', req['home'], 'rules installed on P%d' % req['home'])

    # ---------- measurements ----------
    def _paths(self):
        m = self.monitor.latest
        return m if len(m) == 3 else None

    def _class_rate(self, c):
        return self.monitor.class_rate.get(c, 0.0)

    def _violation(self, c, p, paths):
        """Return a reason string if class c violates its requirement on path p."""
        req, m = self.classes[c], paths[p]
        if req['tput_min'] is not None:
            rates = self.rates[c]
            if len(rates) < B_WINDOW:
                return None
            tput = sum(rates) / len(rates)
            if tput < req['tput_min']:
                # count it only if the network is the cause: path nearly full or lossy.
                # Otherwise the sender itself is slow (start, end, TCP dip) -> not a path problem.
                busy = m['used'] >= BUSY * m['capacity']
                lossy = m['loss_pct'] is not None and m['loss_pct'] >= LOSSY
                if not (busy or lossy):
                    self.logger.info('class %s throughput %.2f < %.1f but P%d is not congested '
                                     '(used %.1f of %g, loss %s%%): sender-limited, not counted',
                                     c, tput, req['tput_min'], p, m['used'], m['capacity'],
                                     m['loss_pct'])
                    return None
                return 'throughput %.2f < %.1f Mbit/s (P%d used %.1f of %g Mbit/s)' % (
                    tput, req['tput_min'], p, m['used'], m['capacity'])
        if req['rtt_max'] is not None and m['rtt_ms'] is not None and m['rtt_ms'] > req['rtt_max']:
            return 'RTT %.1f > %.0f ms' % (m['rtt_ms'], req['rtt_max'])
        if req['loss_max'] is not None and m['loss_pct'] is not None and m['loss_pct'] > req['loss_max']:
            return 'loss %.2f > %.1f %%' % (m['loss_pct'], req['loss_max'])
        return None

    def _feasible(self, c, p, paths):
        req, m = self.classes[c], paths[p]
        rtt_margin, cap_margin = self.params['rtt_margin'], self.params['cap_margin']
        if m['rtt_ms'] is None or m['loss_pct'] is None:
            return False, 'no probe data'
        if req['rtt_max'] is not None and m['rtt_ms'] > rtt_margin * req['rtt_max']:
            return False, 'RTT %.1f > %.0f' % (m['rtt_ms'], rtt_margin * req['rtt_max'])
        if req['loss_max'] is not None and m['loss_pct'] > req['loss_max']:
            return False, 'loss %.2f > %.1f' % (m['loss_pct'], req['loss_max'])
        if m['free'] < cap_margin * req['demand']:
            return False, 'free %.1f < %.1f' % (m['free'], cap_margin * req['demand'])
        return True, 'ok'

    def _best(self, c, cands, paths):
        prefer = self.classes[c]['prefer']
        if prefer == 'free':
            return max(cands, key=lambda p: paths[p]['free'])
        if prefer == 'loss':
            return min(cands, key=lambda p: (paths[p]['loss_pct'], paths[p]['rtt_ms']))
        return min(cands, key=lambda p: paths[p]['rtt_ms'])

    # ---------- main loop ----------
    def _loop(self):
        hub.sleep(INTERVAL + 1.0)          # run about 1 s after the monitor
        while True:
            try:
                self._check_home()
            except Exception as e:
                self.logger.exception('go-home request failed: %s', e)
            try:
                self._step()
            except Exception as e:          # never let the loop die
                self.logger.exception('adaptive step failed: %s', e)
            try:
                self._write_state()
            except Exception as e:
                self.logger.error('could not write adaptive_state.json: %s', e)
            hub.sleep(INTERVAL)

    def _step(self):
        if self.monitor is None:
            self.monitor = app_manager.lookup_service_brick('Monitor')
            if self.monitor is None:
                self.logger.info('waiting for monitor app')
                return
        if len(self.monitor.datapaths) == 8:
            self._load_config()
        paths = self._paths()
        if not paths or any(paths[p]['rtt_ms'] is None for p in paths):
            return
        now = time.time()
        if self.first_data is None:
            self.first_data = now
            self.logger.info('measurements available, warm-up %.0f s', WARMUP)
        self._link_change(paths)
        if now - self.first_data < WARMUP:
            return

        moved = False
        need = self.params['violations']
        for c, req in self.classes.items():
            if self._class_rate(c) < 0.2 * req['demand']:      # class not running
                self.count[c] = 0
                self.active_since[c] = None
                self.rates[c].clear()
                self.reason[c] = ''
                continue
            if self.active_since[c] is None:
                self.active_since[c] = now
            if req['tput_min'] is not None:
                if c == 'B':      # B: delivered rate on S8 port 2 (towards h5)
                    self.rates[c].append(self.monitor.port_rate.get((8, 2), 0.0))
                else:
                    self.rates[c].append(self._class_rate(c))
            if now - self.active_since[c] < WARMUP:            # class just started (TCP ramp-up)
                continue
            p = self.path[c]
            reason = self._violation(c, p, paths)
            self.reason[c] = reason or ''
            if reason is None:
                if self.count[c]:
                    self.logger.info('class %s on P%d back within SLA', c, p)
                self.count[c] = 0
                continue
            self.count[c] += 1
            self.logger.info('class %s on P%d VIOLATION %d/%d: %s',
                             c, p, self.count[c], need, reason)
            self.log(c, 'violation', p, '', '%s (count %d)' % (reason, self.count[c]))
            if self.count[c] < need or moved:
                continue
            if now < self.hold_until[c]:
                self.logger.info('class %s in hold-down for %.0f s more', c, self.hold_until[c] - now)
                continue
            self.count[c] = 0
            checks = {q: self._feasible(c, q, paths) for q in PATH_PORT if q != p}
            detail = '; '.join('P%d %s' % (q, r[1]) for q, r in checks.items())
            cands = [q for q, r in checks.items() if r[0]]
            if not cands:
                self.logger.info('class %s: no feasible alternative (%s), staying on P%d',
                                 c, detail, p)
                self.log(c, 'no_feasible_path', p, p, detail)
                continue
            q = self._best(c, cands, paths)
            if self.mode == 'static':
                self.logger.info('STATIC mode: class %s would move P%d -> P%d (%s)', c, p, q, detail)
                self.log(c, 'static_no_reroute', p, q, detail)
                continue
            self._reroute(c, p, q, detail)
            moved = True                                         # one class per cycle

    def _link_change(self, paths):
        links = dict(self.monitor.link_state)
        if self.last_links is not None and links != self.last_links:
            changed = [k for k in links if links[k] != self.last_links.get(k)]
            for c in self.classes:
                if self._class_rate(c) < 0.2 * self.classes[c]['demand']:
                    continue
                p = self.path[c]
                self.log(c, 'reevaluate', p, '', 'link change %s; current P%d %s' % (
                    ','.join(changed), p, json.dumps({k: paths[p][k] for k in
                                                      ('rtt_ms', 'loss_pct', 'free')})))
            self.logger.info('link change %s: reevaluating all active classes', ','.join(changed))
        self.last_links = links

    def _reset_memory(self):
        for c in self.classes:
            self.count[c] = 0
            self.hold_until[c] = 0.0
            self.active_since[c] = None
            self.reason[c] = ''
            self.rates[c].clear()
        self.first_data = None            # fresh 20 s warm-up before the next decision

    def _check_home(self):
        """UI asked (Reset all / Stop everything): put every class back on its home path."""
        try:
            mtime = os.path.getmtime(HOME_FILE)
        except OSError:
            return
        if mtime == self.home_mtime:
            return
        self.home_mtime = mtime
        for c, req in self.classes.items():
            p, home = self.path.get(c), req['home']
            if p != home and self._install(c, req, home):
                self.logger.info('class %s sent back home: P%s -> P%d', c, p, home)
                self.log(c, 'home', p, home, 'back to preferred path (Reset all)')
                self.path[c] = home
        self._reset_memory()
        self.log('-', 'reset', '', '', 'all classes on preferred paths; warm-up restarts')

    @set_ev_cls(ofp_event.EventOFPSwitchFeatures, CONFIG_DISPATCHER)
    def switch_up(self, ev):
        """S1/S8 (re)connected: base_routes.py installs every class on its home path,
        so the controller's memory must say the same (e.g. topo.py restarted)."""
        if ev.msg.datapath.id in (1, 8):
            for c, req in self.classes.items():
                self.path[c] = req['home']
            self._reset_memory()
            self.logger.info('S%d connected: all classes on their home paths', ev.msg.datapath.id)

    def _write_state(self):
        now = time.time()
        warm = None if self.first_data is None else max(0.0, WARMUP - (now - self.first_data))
        state = {'time': now, 'mode': self.mode, 'params': self.params, 'warmup_left': warm,
                 'classes': {c: {'path': self.path.get(c), 'count': self.count.get(c, 0),
                                 'hold_left': max(0.0, self.hold_until.get(c, 0) - now),
                                 'active': self.active_since.get(c) is not None,
                                 'reason': self.reason.get(c, '')}
                             for c in self.classes}}
        tmp = os.path.join(LOG_DIR, 'adaptive_state.json.tmp')
        with open(tmp, 'w') as f:
            json.dump(state, f)
        os.replace(tmp, os.path.join(LOG_DIR, 'adaptive_state.json'))

    # ---------- rule update ----------
    def _match(self, parser, dpid, req):
        l4 = 'tcp' if req['proto'] == 6 else 'udp'
        if dpid == 1:
            m = {'ipv4_src': req['src'], 'ipv4_dst': req['dst'], l4 + '_dst': req['port']}
        else:
            m = {'ipv4_src': req['dst'], 'ipv4_dst': req['src'], l4 + '_src': req['port']}
        return parser.OFPMatch(eth_type=0x0800, ip_proto=req['proto'], **m)

    def _install(self, c, req, q, add=False):
        """Point class c's rules on S1 and S8 at path q (ADD for a new class)."""
        for dpid in (1, 8):
            dp = self.monitor.datapaths.get(dpid) if self.monitor else None
            if dp is None:
                self.logger.error('S%d not connected, cannot update class %s', dpid, c)
                return False
            ofp, parser = dp.ofproto, dp.ofproto_parser
            inst = [parser.OFPInstructionActions(ofp.OFPIT_APPLY_ACTIONS,
                                                 [parser.OFPActionOutput(PATH_PORT[q])])]
            dp.send_msg(parser.OFPFlowMod(
                datapath=dp, cookie=req['cookie'],
                command=ofp.OFPFC_ADD if add else ofp.OFPFC_MODIFY_STRICT, priority=300,
                match=self._match(parser, dpid, req), instructions=inst))
            barrier = parser.OFPBarrierRequest(dp)
            dp.set_xid(barrier)
            self.pending[(dpid, barrier.xid)] = (c, time.time())
            dp.send_msg(barrier)
        return True

    def _delete_rules(self, c, req):
        for dpid in (1, 8):
            dp = self.monitor.datapaths.get(dpid) if self.monitor else None
            if dp is None:
                continue
            ofp, parser = dp.ofproto, dp.ofproto_parser
            dp.send_msg(parser.OFPFlowMod(
                datapath=dp, command=ofp.OFPFC_DELETE_STRICT, priority=300,
                out_port=ofp.OFPP_ANY, out_group=ofp.OFPG_ANY,
                match=self._match(parser, dpid, req)))
        self.logger.info('class %s rules removed from S1/S8', c)

    def _reroute(self, c, p, q, detail):
        if not self._install(c, self.classes[c], q):
            return
        self.path[c] = q
        self.hold_until[c] = time.time() + self.params['hold_down']
        self.rates[c].clear()
        self.logger.info('REROUTE class %s: P%d -> P%d (%s); hold-down %.0f s',
                         c, p, q, detail, self.params['hold_down'])
        self.log(c, 'reroute', p, q, detail)

    @set_ev_cls(ofp_event.EventOFPBarrierReply, MAIN_DISPATCHER)
    def barrier_reply(self, ev):
        key = (ev.msg.datapath.id, ev.msg.xid)
        if key in self.pending:
            c, t = self.pending.pop(key)
            ms = (time.time() - t) * 1000
            self.logger.info('class %s rules confirmed on S%d (%.1f ms)', c, key[0], ms)
            self.log(c, 'confirmed', self.path.get(c, ''), '', 'S%d barrier %.1f ms' % (key[0], ms))
