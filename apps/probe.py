#!/usr/bin/env python3
"""Path probes (design section 6.1).

Echo server (on h4):   python3 probe.py echo
Sender (on h1):        python3 probe.py send --dst 10.0.0.4

Ports 7001/7002/7003 are pinned to Path 1/2/3 by the controller.
The sender sends 50 probes/s per path. Every 2 s it records, per path:
  rtt_ms  = median RTT of replies received in the last 2 s
  loss    = % of probes lost in the last 20 s (no reply within 3 s = lost)
Output: logs/probe_state.json (latest values, read by the controller)
        logs/probes.csv       (history, for analysis)
"""
import argparse, csv, json, os, select, socket, struct, statistics, time

PORTS = {1: 7001, 2: 7002, 3: 7003}
FMT = '!Id'                       # sequence number, send time
LOG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'logs')


def echo():
    socks = []
    for port in PORTS.values():
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.bind(('0.0.0.0', port))
        socks.append(s)
    print('probe echo listening on', list(PORTS.values()), flush=True)
    while True:
        ready, _, _ = select.select(socks, [], [])
        for s in ready:
            data, addr = s.recvfrom(2048)
            s.sendto(data, addr)          # reply from port 700x -> same path back


def send(dst, pps, interval, window, timeout):
    os.makedirs(LOG_DIR, exist_ok=True)
    state_file = os.path.join(LOG_DIR, 'probe_state.json')
    csv_file = open(os.path.join(LOG_DIR, 'probes.csv'), 'w', newline='')
    out = csv.writer(csv_file)
    out.writerow(['time', 'path', 'rtt_ms', 'loss_pct', 'sent_in_window'])

    socks, sent, rtts = {}, {}, {}
    for p, port in PORTS.items():
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect((dst, port))
        socks[p] = s
        sent[p] = {}            # seq -> [send_time, replied?]
        rtts[p] = []            # RTTs received in the current interval
    by_fd = {s.fileno(): p for p, s in socks.items()}

    seq = 0
    gap = 1.0 / pps
    start = time.time()
    next_send = start
    next_report = start + interval
    print('sending probes to %s at %d pps per path' % (dst, pps), flush=True)

    while True:
        now = time.time()
        if now >= next_send:
            seq += 1
            for p, s in socks.items():
                try:
                    s.send(struct.pack(FMT, seq, now) + b'x' * 52)
                except OSError:
                    pass
                sent[p][seq] = [now, False]
            next_send += gap

        if now >= next_report:
            state = {'time': now, 'paths': {}}
            for p in PORTS:
                # probes old enough to judge (> timeout) and inside the window
                judged = [v for v in sent[p].values()
                          if now - window - timeout <= v[0] <= now - timeout]
                lost = sum(1 for v in judged if not v[1])
                loss = 100.0 * lost / len(judged) if judged else None
                rtt = statistics.median(rtts[p]) if rtts[p] else None
                state['paths'][str(p)] = {'rtt_ms': rtt, 'loss_pct': loss,
                                          'samples': len(judged)}
                out.writerow([round(now, 3), p,
                              None if rtt is None else round(rtt, 2),
                              None if loss is None else round(loss, 2), len(judged)])
                rtts[p] = []
                for k in [k for k, v in sent[p].items() if v[0] < now - window - timeout - 5]:
                    del sent[p][k]
            csv_file.flush()
            tmp = state_file + '.tmp'
            with open(tmp, 'w') as f:
                json.dump(state, f)
            os.replace(tmp, state_file)        # atomic write
            print(' | '.join('P%s rtt=%s loss=%s' % (
                p, 'n/a' if v['rtt_ms'] is None else '%.1fms' % v['rtt_ms'],
                'n/a' if v['loss_pct'] is None else '%.1f%%' % v['loss_pct'])
                for p, v in state['paths'].items()), flush=True)
            next_report += interval

        wait = max(0.0, min(next_send, next_report) - time.time())
        ready, _, _ = select.select(list(socks.values()), [], [], wait)
        for s in ready:
            try:
                data = s.recv(2048)
            except OSError:
                continue
            p = by_fd[s.fileno()]
            n, t = struct.unpack(FMT, data[:12])
            rec = sent[p].get(n)
            rtt = (time.time() - t) * 1000.0
            if rec and not rec[1] and rtt <= timeout * 1000.0:
                rec[1] = True
                rtts[p].append(rtt)


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('mode', choices=['echo', 'send'])
    ap.add_argument('--dst', default='10.0.0.4')
    ap.add_argument('--pps', type=int, default=50)
    ap.add_argument('--interval', type=float, default=2.0)
    ap.add_argument('--window', type=float, default=20.0)
    ap.add_argument('--timeout', type=float, default=3.0)
    a = ap.parse_args()
    if a.mode == 'echo':
        echo()
    else:
        send(a.dst, a.pps, a.interval, a.window, a.timeout)
