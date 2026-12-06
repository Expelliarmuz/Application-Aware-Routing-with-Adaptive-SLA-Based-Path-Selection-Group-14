# Application-Aware Routing with Adaptive SLA-Based Path Selection

MITS 5200G Advanced Communication Networks, Topic 8, Group 14.

An SDN controller (OS-Ken) watches three paths in a Mininet network with probe packets. Three applications have different requirements (real-time communication, bulk data transfer, reliability-sensitive transactions). When an application's path breaks its requirement three checks in a row, the controller moves only that application to another path that meets the requirement, by changing one rule on S1 and one on S8. A web page at `http://localhost:8080` shows it live and lets you change links and requirements.


## Folder layout

| Folder | What it is |
| --- | --- |
| `topology/` | `topo.py` (Mininet network, `linkset`/`linkshow`, starts the page) and `ui_server.py` (the page's web server) |
| `controller/` | `base_routes.py` (fixed rules), `monitor.py` (measurement), `adaptive.py` (requirement checks and rerouting) |
| `apps/` | `probe.py` (path probes), `udp_app.py` (traffic for classes A and C; class B uses iperf3) |
| `config/requirements.json` | Classes, limits and controller settings (the page edits it, the controller reloads it within 2 s) |
| `ui/index.html` | The web page |
| `logs/` | Run output |

```
cd ~/acn-project/controller && osken-manager base_routes.py monitor.py adaptive.py
```

```
cd ~/acn-project && sudo python3 topology/topo.py
```

Then open `http://localhost:8080` in Firefox inside the VM and click **Start probes + all classes**.
