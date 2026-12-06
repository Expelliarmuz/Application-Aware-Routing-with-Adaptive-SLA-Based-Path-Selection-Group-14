"""ACN Topic 8 baseline controller (OS-Ken, OpenFlow 1.3).

Installs the proactive rules from the design (Table 6), no flooding:
  400  probe pinning on S1/S8 (UDP 7001/7002/7003 -> Path 1/2/3)
  300  class rules on S1/S8 (A -> Path 1, B -> Path 2, C -> Path 3)
  200  host delivery on S1/S8
  100  path transit on S2-S7 (port 1 <-> port 2)
   50  default IPv4 on S1/S8 via DEFAULT_PATH
    0  table-miss -> controller (logged only)

The class list is read from ../config/requirements.json each time a switch
connects (edited from the web UI); the built-in list below is the fallback.

Run:  osken-manager base_routes.py
"""
import json, os
from os_ken.base import app_manager
from os_ken.controller import ofp_event
from os_ken.controller.handler import CONFIG_DISPATCHER, MAIN_DISPATCHER, set_ev_cls
from os_ken.ofproto import ofproto_v1_3
from os_ken.lib.packet import packet, ethernet

PATH_PORT = {1: 4, 2: 5, 3: 6}      # S1/S8 port towards Path 1/2/3
DEFAULT_PATH = 3
LEFT = {'10.0.0.1': 1, '10.0.0.2': 2, '10.0.0.3': 3}    # hosts on S1
RIGHT = {'10.0.0.4': 1, '10.0.0.5': 2, '10.0.0.6': 3}   # hosts on S8

# name, ip_proto (6 TCP / 17 UDP), src, dst, port, home path, cookie
CLASSES = [
    ('A', 17, '10.0.0.1', '10.0.0.4', 5001, 1, 1),
    ('B', 6,  '10.0.0.2', '10.0.0.5', 5201, 2, 2),
    ('C', 17, '10.0.0.3', '10.0.0.6', 5002, 3, 3),
]
CONFIG = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'config',
                      'requirements.json')


def load_classes():
    """Classes from requirements.json, or the built-in list if the file is missing/bad."""
    try:
        with open(CONFIG) as f:
            cfg = json.load(f)
        out = []
        for name, c in cfg['classes'].items():
            out.append((name, 6 if c['proto'] == 'tcp' else 17,
                        '10.0.0.%s' % c['src'][1:], '10.0.0.%s' % c['dst'][1:],
                        int(c['port']), int(c['home']), int(c['cookie'])))
        return sorted(out, key=lambda x: x[6])
    except (OSError, ValueError, KeyError, TypeError):
        return CLASSES
PROBES = {1: 7001, 2: 7002, 3: 7003}    # probe UDP port pinned to each path


class BaseRoutes(app_manager.OSKenApp):
    OFP_VERSIONS = [ofproto_v1_3.OFP_VERSION]

    def add_flow(self, dp, prio, match, out_port=None, cookie=0):
        ofp, p = dp.ofproto, dp.ofproto_parser
        if out_port is None:
            actions = [p.OFPActionOutput(ofp.OFPP_CONTROLLER, 128)]
        else:
            actions = [p.OFPActionOutput(out_port)]
        inst = [p.OFPInstructionActions(ofp.OFPIT_APPLY_ACTIONS, actions)]
        dp.send_msg(p.OFPFlowMod(datapath=dp, priority=prio, match=match,
                                 instructions=inst, cookie=cookie))

    @set_ev_cls(ofp_event.EventOFPSwitchFeatures, CONFIG_DISPATCHER)
    def switch_up(self, ev):
        dp = ev.msg.datapath
        p = dp.ofproto_parser
        sid = dp.id
        self.add_flow(dp, 0, p.OFPMatch())                     # table-miss

        if 2 <= sid <= 7:                                      # transit
            self.add_flow(dp, 100, p.OFPMatch(in_port=1), 2)
            self.add_flow(dp, 100, p.OFPMatch(in_port=2), 1)
        elif sid in (1, 8):
            local, remote = (LEFT, RIGHT) if sid == 1 else (RIGHT, LEFT)
            for ip, port in local.items():                     # host delivery
                self.add_flow(dp, 200, p.OFPMatch(eth_type=0x0800, ipv4_dst=ip), port)
            for ip in remote:                                  # default IPv4
                self.add_flow(dp, 50, p.OFPMatch(eth_type=0x0800, ipv4_dst=ip),
                              PATH_PORT[DEFAULT_PATH])
            for name, proto, src, dst, port, path, n in load_classes():
                l4 = 'tcp' if proto == 6 else 'udp'
                if sid == 1:    # forward direction: match destination port
                    m = {'ipv4_src': src, 'ipv4_dst': dst, l4 + '_dst': port}
                else:           # reverse direction on S8: match source port
                    m = {'ipv4_src': dst, 'ipv4_dst': src, l4 + '_src': port}
                self.add_flow(dp, 300, p.OFPMatch(eth_type=0x0800, ip_proto=proto, **m),
                              PATH_PORT[path], cookie=n)
            for path, port in PROBES.items():                  # probe pinning
                if sid == 1:    # h1 -> h4 probes
                    m = {'ipv4_src': '10.0.0.1', 'ipv4_dst': '10.0.0.4', 'udp_dst': port}
                else:           # h4 -> h1 replies
                    m = {'ipv4_src': '10.0.0.4', 'ipv4_dst': '10.0.0.1', 'udp_src': port}
                self.add_flow(dp, 400, p.OFPMatch(eth_type=0x0800, ip_proto=17, **m),
                              PATH_PORT[path], cookie=0x10 + path)
        self.logger.info('s%d connected, base rules installed', sid)

    @set_ev_cls(ofp_event.EventOFPPacketIn, MAIN_DISPATCHER)
    def packet_in(self, ev):
        msg = ev.msg
        eth = packet.Packet(msg.data).get_protocol(ethernet.ethernet)
        self.logger.info('table-miss on s%d in_port=%s eth_type=0x%04x (dropped)',
                         msg.datapath.id, msg.match['in_port'], eth.ethertype if eth else 0)
