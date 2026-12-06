#!/usr/bin/env python3
"""Constant-rate UDP application for Class A and Class C.

Each datagram carries a sequence number and a send timestamp. Hosts in
Mininet share the VM clock, so the receiver can measure one-way delay.

Class A (real-time, 2 Mbit/s):
  h4: python3 udp_app.py recv --port 5001 --name classA
  h1: python3 udp_app.py send --dst 10.0.0.4 --port 5001 --rate 2 --size 1000 --time 60
Class C (transactions, 1 Mbit/s, small messages):
  h6: python3 udp_app.py recv --port 5002 --name classC --late-ms 80
  h3: python3 udp_app.py send --dst 10.0.0.6 --port 5002 --rate 1 --size 200 --time 60

The receiver prints and logs (logs/<name>.csv) once per second:
  throughput, mean one-way delay, jitter, lost, out-of-order, late messages.
"""
import argparse, csv, os, socket, struct, time

FMT = '!Id'                       # sequence number, send time
HDR = struct.calcsize(FMT)
LOG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'logs')


def send(dst, port, rate_mbps, size, duration):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    pps = rate_mbps * 1e6 / (size * 8)
    gap = 1.0 / pps
    pad = b'x' * max(0, size - HDR)
    print('sending to %s:%d at %.2f Mbit/s (%.0f pkt/s, %d B) for %ds'
          % (dst, port, rate_mbps, pps, size, duration), flush=True)
    start = time.time()
    nxt, seq = start, 0
    while time.time() - start < duration:
        seq += 1
        s.sendto(struct.pack(FMT, seq, time.time()) + pad, (dst, port))
        nxt += gap
        delay = nxt - time.time()
        if delay < -0.05:       # VM stalled: skip missed packets, do not burst
            nxt, delay = time.time(), 0
        if delay > 0:
            time.sleep(delay)
    print('done, sent %d datagrams' % seq, flush=True)


def recv(port, name, late_ms):
    os.makedirs(LOG_DIR, exist_ok=True)
    f = open(os.path.join(LOG_DIR, name + '.csv'), 'w', newline='')
    out = csv.writer(f)
    out.writerow(['time', 'rx_pkts', 'mbps', 'delay_ms', 'jitter_ms',
                  'lost', 'out_of_order', 'late', 'total_lost_pct'])
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(('0.0.0.0', port))
    s.settimeout(0.2)
    print('%s receiving on UDP %d' % (name, port), flush=True)

    highest, total_rx, total_lost = 0, 0, 0
    jitter, last_transit = 0.0, None
    rx = nbytes = lost = ooo = late = 0
    delays = []
    next_report = time.time() + 1.0
    while True:
        try:
            data = s.recv(65535)
        except socket.timeout:
            data = None
        now = time.time()
        if data:
            seq, t = struct.unpack(FMT, data[:HDR])
            d = (now - t) * 1000.0
            rx += 1
            total_rx += 1
            nbytes += len(data)
            delays.append(d)
            if last_transit is not None:              # RFC 3550 jitter
                jitter += (abs(d - last_transit) - jitter) / 16.0
            last_transit = d
            if d > late_ms:
                late += 1
            if seq > highest:
                gap = seq - highest - 1
                lost += gap
                total_lost += gap
                highest = seq
            else:                                     # arrived after a later one
                ooo += 1
                lost -= 1                             # it was counted as lost
                total_lost -= 1
        if now >= next_report:
            if rx or lost:
                mbps = nbytes * 8 / 1e6
                dly = sum(delays) / len(delays) if delays else 0.0
                tl = 100.0 * total_lost / max(1, highest)
                out.writerow([round(now, 3), rx, round(mbps, 3), round(dly, 2),
                              round(jitter, 2), lost, ooo, late, round(tl, 2)])
                f.flush()
                print('%s %.2f Mbit/s delay=%.1fms jitter=%.2fms lost=%d ooo=%d late=%d (total loss %.2f%%)'
                      % (name, mbps, dly, jitter, lost, ooo, late, tl), flush=True)
            rx = nbytes = lost = ooo = late = 0
            delays = []
            next_report += 1.0


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('mode', choices=['send', 'recv'])
    ap.add_argument('--dst', default='10.0.0.4')
    ap.add_argument('--port', type=int, default=5001)
    ap.add_argument('--rate', type=float, default=2.0, help='Mbit/s')
    ap.add_argument('--size', type=int, default=1000, help='bytes per datagram')
    ap.add_argument('--time', type=int, default=60, help='seconds')
    ap.add_argument('--name', default='app')
    ap.add_argument('--late-ms', type=float, default=1e9)
    a = ap.parse_args()
    if a.mode == 'send':
        send(a.dst, a.port, a.rate, a.size, a.time)
    else:
        recv(a.port, a.name, a.late_ms)
