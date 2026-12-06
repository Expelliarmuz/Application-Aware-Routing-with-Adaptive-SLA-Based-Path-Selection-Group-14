"""ACN Topic 8 monitoring app (OS-Ken, OpenFlow 1.3). Design section 6.1.

Runs next to base_routes.py:   osken-manager base_routes.py monitor.py
Every 2 s it:
  - requests port statistics from all switches and flow statistics from S1
  - computes the used rate on every core link and the free capacity per path
    (capacity from logs/link_state.json written by the linkset command)
  - reads probe RTT/loss from logs/probe_state.json (ignored if stale)
  - computes each class rate (S1 class rule counters; Class B also from S8 port 2)
  - logs logs/path_metrics.csv and logs/class_metrics.csv
  - reports link changes found in link_state.json
  - writes logs/monitor_state.json (latest values, read by the web UI)
It only measures. It does not change any route (adaptive.py does that).
"""
import csv, json, os, time
from os_ken.base import app_manager
from os_ken.controller import ofp_event
from os_ken.controller.handler import MAIN_DISPATCHER, DEAD_DISPATCHER, set_ev_cls
from os_ken.ofproto import ofproto_v1_3
from os_ken.lib import hub

INTERVAL = 2.0
PROBE_MAX_AGE = 6.0           # probe results older than this are stale
LOG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'logs')

# core link -> (switch A, port on A, switch B, port on B), as in topo.py
CORE_LINKS = {
    's1-s2': (1, 4, 2, 1), 's2-s3': (2, 2, 3, 1), 's3-s8': (3, 2, 8, 4),
    's1-s4': (1, 5, 4, 1), 's4-s5': (4, 2, 5, 1), 's5-s8': (5, 2, 8, 5),
    's1-s6': (1, 6, 6, 1), 's6-s7': (6, 2, 7, 1), 's7-s8': (7, 2, 8, 6),
}
PATH_LINKS = {1: ['s1-s2', 's2-s3', 's3-s8'],
              2: ['s1-s4', 's4-s5', 's5-s8'],
              3: ['s1-s6', 's6-s7', 's7-s8']}
DESIGN_BW = {'s1-s2': 10, 's2-s3': 10, 's3-s8': 10, 's1-s4': 50, 's4-s5': 50,
             's5-s8': 50, 's1-s6': 20, 's6-s7': 20, 's7-s8': 20}
CLASS_COOKIES = {1: 'A', 2: 'B', 3: 'C'}
CONFIG = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'config',
                      'requirements.json')


def class_cookies():
    """cookie -> class name, from requirements.json (classes can be added in the UI)."""
    try:
        with open(CONFIG) as f:
            return {int(c['cookie']): n for n, c in json.load(f)['classes'].items()}
    except (OSError, ValueError, KeyError, TypeError):
        return CLASS_COOKIES


class Monitor(app_manager.OSKenApp):
    OFP_VERSIONS = [ofproto_v1_3.OFP_VERSION]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.datapaths = {}
        self.port_prev = {}       # (dpid, port) -> (time, tx_bytes)
        self.port_rate = {}       # (dpid, port) -> Mbit/s
        self.flow_prev = {}       # cookie -> (time, bytes)
        self.class_rate = {}      # 'A'/'B'/'C' -> Mbit/s
        self.link_state = {}
        self.latest = {}          # latest measurements, for the adaptive app later
        os.makedirs(LOG_DIR, exist_ok=True)
        self.path_csv = self._csv('path_metrics.csv',
                                  ['time', 'path', 'rtt_ms', 'loss_pct', 'capacity_mbps',
                                   'used_mbps', 'free_mbps', 'probe_fresh'])
        self.class_csv = self._csv('class_metrics.csv',
                                   ['time', 'class', 'rate_mbps', 'b_s8_port_mbps'])
        hub.spawn(self._loop)

    def _csv(self, name, header):
        f = open(os.path.join(LOG_DIR, name), 'w', newline='')
        w = csv.writer(f)
        w.writerow(header)
        return f, w

    @set_ev_cls(ofp_event.EventOFPStateChange, [MAIN_DISPATCHER, DEAD_DISPATCHER])
    def state_change(self, ev):
        dp = ev.datapath
        if ev.state == MAIN_DISPATCHER:
            self.datapaths[dp.id] = dp
        elif dp.id in self.datapaths:
            del self.datapaths[dp.id]

    def _loop(self):
        while True:
            hub.sleep(INTERVAL)
            for dp in list(self.datapaths.values()):
                p = dp.ofproto_parser
                dp.send_msg(p.OFPPortStatsRequest(dp, 0, dp.ofproto.OFPP_ANY))
                if dp.id == 1:
                    dp.send_msg(p.OFPFlowStatsRequest(dp))
            hub.sleep(0.3)                    # let the replies arrive
            if len(self.datapaths) == 8:
                self._report()

    @set_ev_cls(ofp_event.EventOFPPortStatsReply, MAIN_DISPATCHER)
    def port_stats(self, ev):
        now = time.time()
        dpid = ev.msg.datapath.id
        for s in ev.msg.body:
            key = (dpid, s.port_no)
            prev = self.port_prev.get(key)
            if prev and now > prev[0]:
                self.port_rate[key] = (s.tx_bytes - prev[1]) * 8 / (now - prev[0]) / 1e6
            self.port_prev[key] = (now, s.tx_bytes)

    @set_ev_cls(ofp_event.EventOFPFlowStatsReply, MAIN_DISPATCHER)
    def flow_stats(self, ev):
        now = time.time()
        cookies = class_cookies()
        for name in list(self.class_rate):          # class deleted in the UI
            if name not in cookies.values():
                del self.class_rate[name]
        for s in ev.msg.body:
            name = cookies.get(s.cookie)
            if name is None or s.priority != 300:
                continue
            prev = self.flow_prev.get(s.cookie)
            if prev and now > prev[0] and s.byte_count >= prev[1]:
                self.class_rate[name] = (s.byte_count - prev[1]) * 8 / (now - prev[0]) / 1e6
            self.flow_prev[s.cookie] = (now, s.byte_count)

    def _read_json(self, name):
        try:
            with open(os.path.join(LOG_DIR, name)) as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def _capacities(self):
        st = self._read_json('link_state.json')
        links = st['links'] if st else {}
        caps = {}
        for key in CORE_LINKS:
            caps[key] = float(links[key]['bw']) if key in links else DESIGN_BW[key]
            new = links.get(key)
            old = self.link_state.get(key)
            if old is not None and new is not None and new != old:
                self.logger.info('LINK CHANGE %s: %s -> %s (reevaluating paths using it)',
                                 key, old, new)
            if new is not None:
                self.link_state[key] = new
        return caps

    def _report(self):
        now = time.time()
        caps = self._capacities()
        probe = self._read_json('probe_state.json')
        fresh = bool(probe) and now - probe.get('time', 0) <= PROBE_MAX_AGE
        if probe and not fresh:
            self.logger.info('probe results are stale (%.0f s old), ignored',
                             now - probe.get('time', 0))
        f, w = self.path_csv
        parts = []
        for path, links in PATH_LINKS.items():
            used, free = 0.0, None
            for key in links:
                a, pa, b, pb = CORE_LINKS[key]
                u = max(self.port_rate.get((a, pa), 0.0), self.port_rate.get((b, pb), 0.0))
                used = max(used, u)
                left = caps[key] - u
                free = left if free is None else min(free, left)
            cap = min(caps[k] for k in links)
            pr = probe['paths'].get(str(path), {}) if fresh else {}
            rtt, loss = pr.get('rtt_ms'), pr.get('loss_pct')
            self.latest[path] = {'rtt_ms': rtt, 'loss_pct': loss, 'capacity': cap,
                                 'used': used, 'free': free, 'time': now}
            w.writerow([round(now, 3), path, rtt and round(rtt, 2),
                        loss if loss is None else round(loss, 2), cap,
                        round(used, 3), round(free, 3), fresh])
            parts.append('P%d rtt=%s loss=%s cap=%g used=%.2f free=%.2f' % (
                path, '-' if rtt is None else '%.1fms' % rtt,
                '-' if loss is None else '%.1f%%' % loss, cap, used, free))
        f.flush()
        b_port = self.port_rate.get((8, 2), 0.0)     # S8 port towards h5
        f, w = self.class_csv
        names = sorted(set('ABC') | set(self.class_rate))
        for name in names:
            w.writerow([round(now, 3), name, round(self.class_rate.get(name, 0.0), 3),
                        round(b_port, 3) if name == 'B' else ''])
        f.flush()
        self._write_state(now, fresh, b_port)
        self.logger.info(' | '.join(parts))
        extra = ''.join(' %s=%.2f' % (n, self.class_rate.get(n, 0.0))
                        for n in names if n not in 'ABC')
        self.logger.info('   classes: A=%.2f B=%.2f (S8 port: %.2f) C=%.2f%s Mbit/s',
                         self.class_rate.get('A', 0.0), self.class_rate.get('B', 0.0),
                         b_port, self.class_rate.get('C', 0.0), extra)

    def _write_state(self, now, fresh, b_port):
        state = {'time': now, 'probe_fresh': fresh, 'b_s8_port': b_port,
                 'paths': {str(p): v for p, v in self.latest.items()},
                 'classes': dict(self.class_rate)}
        tmp = os.path.join(LOG_DIR, 'monitor_state.json.tmp')
        with open(tmp, 'w') as f:
            json.dump(state, f)
        os.replace(tmp, os.path.join(LOG_DIR, 'monitor_state.json'))
