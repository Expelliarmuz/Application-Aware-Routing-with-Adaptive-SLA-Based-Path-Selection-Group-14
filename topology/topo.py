#!/usr/bin/env python3
"""ACN Topic 8 topology: 8 switches, 6 hosts, 3 paths, 15 links.
Path 1: S1-S2-S3-S8  10 Mbit/s, 2 ms per link, 1% loss on S2-S3
Path 2: S1-S4-S5-S8  50 Mbit/s, 10 ms per link, 0.1% loss on S4-S5
Path 3: S1-S6-S7-S8  20 Mbit/s, 5 ms per link, 0% loss
Core links: 50-packet queue. Host links: 100 Mbit/s, no delay, no loss, 1000-packet queue
(host links are not part of the path model, so they must never drop packets).
Extra CLI commands (link-change utility, design section 7):
  linkset s4 s5 bw=5            change bandwidth (Mbit/s), delay (ms) and/or loss (%)
  linkset s2 s3 delay=30 loss=5
  linkshow                      show the current settings of all core links
Web UI: topo.py also starts the demo page at http://localhost:8080 (ui_server.py).
Run from ~/acn-project:  sudo python3 topology/topo.py   (start the controller first)
"""
import csv, json, os, threading, time
from mininet.topo import Topo
from mininet.net import Mininet
from mininet.node import RemoteController, OVSSwitch
from mininet.link import TCLink
from mininet.cli import CLI
from mininet.log import setLogLevel, info

QUEUE = 50
HOST_LINK = dict(bw=100, delay='0ms', loss=0, max_queue_size=1000)
LOG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'logs')
STATE_FILE = os.path.join(LOG_DIR, 'link_state.json')
EVENT_FILE = os.path.join(LOG_DIR, 'link_events.csv')

# (switch A, port on A, switch B, port on B, bw Mbit/s, delay, loss %)
CORE_LINKS = [
    # Path 1
    ('s1', 4, 's2', 1, 10, '2ms', 0),
    ('s2', 2, 's3', 1, 10, '2ms', 1),
    ('s3', 2, 's8', 4, 10, '2ms', 0),
    # Path 2
    ('s1', 5, 's4', 1, 50, '10ms', 0),
    ('s4', 2, 's5', 1, 50, '10ms', 0.1),
    ('s5', 2, 's8', 5, 50, '10ms', 0),
    # Path 3
    ('s1', 6, 's6', 1, 20, '5ms', 0),
    ('s6', 2, 's7', 1, 20, '5ms', 0),
    ('s7', 2, 's8', 6, 20, '5ms', 0),
]

LINK_STATE = {}   # 's4-s5' -> {'bw': 50, 'delay': '10ms', 'loss': 0.1, 'max_queue_size': 50}
DESIGN = {}       # the same, with the design values (for "reset" in the UI)
NET = None
LINK_LOCK = threading.Lock()      # linkset from the CLI and from the UI never overlap
PATH_LINKS = {1: ['s1-s2', 's2-s3', 's3-s8'], 2: ['s1-s4', 's4-s5', 's5-s8'],
              3: ['s1-s6', 's6-s7', 's7-s8']}


def link_key(a, b):
    a, b = sorted([a, b], key=lambda s: int(s[1:]))
    return '%s-%s' % (a, b)


def save_state():
    os.makedirs(LOG_DIR, exist_ok=True)
    tmp = STATE_FILE + '.tmp'
    with open(tmp, 'w') as f:
        json.dump({'time': time.time(), 'links': LINK_STATE}, f, indent=1)
    os.chmod(tmp, 0o644)
    os.replace(tmp, STATE_FILE)            # atomic write, read by the controller


def log_event(key, old, new):
    first = not os.path.exists(EVENT_FILE)
    with open(EVENT_FILE, 'a', newline='') as f:
        w = csv.writer(f)
        if first:
            w.writerow(['time', 'link', 'old', 'new'])
        w.writerow([round(time.time(), 3), key, json.dumps(old), json.dumps(new)])


class AcnTopo(Topo):
    def build(self):
        for i in range(1, 9):
            self.addSwitch('s%d' % i, dpid='%016x' % i, protocols='OpenFlow13')

        for i in range(1, 7):
            self.addHost('h%d' % i, ip='10.0.0.%d/24' % i, mac='00:00:00:00:00:%02x' % i)

        # h1-h3 on S1 ports 1-3, h4-h6 on S8 ports 1-3
        for n, h in enumerate(['h1', 'h2', 'h3'], start=1):
            self.addLink(h, 's1', port2=n, **HOST_LINK)
        for n, h in enumerate(['h4', 'h5', 'h6'], start=1):
            self.addLink(h, 's8', port2=n, **HOST_LINK)

        for a, pa, b, pb, bw, delay, loss in CORE_LINKS:
            self.addLink(a, b, port1=pa, port2=pb, bw=bw, delay=delay,
                         loss=loss, max_queue_size=QUEUE)


def apply_link(key, new):
    """Apply new settings to a core link (both ends), save and log them."""
    with LINK_LOCK:
        old = LINK_STATE[key]
        a, b = key.split('-')
        for link in NET.linksBetween(NET[a], NET[b]):
            for intf in (link.intf1, link.intf2):
                intf.config(bw=new['bw'], delay=new['delay'], loss=new['loss'],
                            max_queue_size=new['max_queue_size'])
        LINK_STATE[key] = new
        save_state()
        log_event(key, old, new)
    msg = '%s: %s  ->  %s' % (key, fmt(old), fmt(new))
    print('\n' + msg)
    return msg


class AcnCLI(CLI):
    def do_linkset(self, line):
        """linkset sA sB [bw=Mbit/s] [delay=ms] [loss=%] [queue=packets]
        Change an inter-switch link. All settings are re-applied to both ends."""
        args = line.split()
        if len(args) < 3:
            print('usage: linkset s4 s5 bw=5 [delay=30] [loss=5] [queue=50]')
            return
        key = link_key(args[0], args[1])
        if key not in LINK_STATE:
            print('no core link %s (core links: %s)' % (key, ' '.join(LINK_STATE)))
            return
        old = LINK_STATE[key]
        new = dict(old)
        try:
            for kv in args[2:]:
                name, _, val = kv.partition('=')
                if name == 'bw':
                    new['bw'] = float(val)
                elif name == 'delay':
                    new['delay'] = '%gms' % float(val.replace('ms', ''))
                elif name == 'loss':
                    new['loss'] = float(val.replace('%', ''))
                elif name == 'queue':
                    new['max_queue_size'] = int(val)
                else:
                    raise ValueError(name)
        except ValueError:
            print('bad argument: %s' % kv)
            return
        apply_link(key, new)

    def do_linkshow(self, line):
        """linkshow: show the current settings of all core links"""
        for key, s in LINK_STATE.items():
            print('%-6s %s' % (key, fmt(s)))


def fmt(s):
    return 'bw=%gMbit/s delay=%s loss=%g%%' % (s['bw'], s['delay'], s['loss'])


def run():
    global NET
    net = Mininet(topo=AcnTopo(), switch=OVSSwitch, link=TCLink,
                  controller=None, autoSetMacs=False, autoStaticArp=True)
    net.addController('c0', controller=RemoteController, ip='127.0.0.1', port=6653)
    net.start()
    for h in net.hosts:   # keep IPv6 out of the flow tables
        for opt in ('all', 'default', 'lo'):
            h.cmd('sysctl -qw net.ipv6.conf.%s.disable_ipv6=1' % opt)
    NET = net
    for a, pa, b, pb, bw, delay, loss in CORE_LINKS:
        LINK_STATE[link_key(a, b)] = {'bw': bw, 'delay': delay, 'loss': loss,
                                      'max_queue_size': QUEUE}
        DESIGN[link_key(a, b)] = dict(LINK_STATE[link_key(a, b)])
    save_state()
    info('*** Topology up: 8 switches, 6 hosts, 15 links\n')
    info('*** Link state written to %s\n' % os.path.abspath(STATE_FILE))
    traffic = None
    try:
        import ui_server
        traffic = ui_server.start(net, LINK_STATE, [link_key(a, b) for a, _, b, *_ in CORE_LINKS],
                                  PATH_LINKS, apply_link, DESIGN)
        info('*** Web UI: open http://localhost:%d in Firefox\n' % ui_server.PORT)
    except Exception as e:                      # the CLI still works without the UI
        info('*** Web UI not started (%s); use the CLI commands\n' % e)
    AcnCLI(net)
    if traffic:
        traffic.stop_everything()
    net.stop()


if __name__ == '__main__':
    setLogLevel('info')
    run()
