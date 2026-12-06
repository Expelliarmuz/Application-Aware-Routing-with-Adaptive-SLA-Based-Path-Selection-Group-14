# Application-Aware Routing with Adaptive SLA-Based Path Selection

MITS 5200G Advanced Communication Networks, Topic 8, Group 14.

An SDN controller (OS-Ken) watches three paths in a Mininet network with probe packets. Three applications have different requirements (real-time communication, bulk data transfer, reliability-sensitive transactions). When an application's path breaks its requirement three checks in a row, the controller moves only that application to another path that meets the requirement, by changing one rule on S1 and one on S8. A web page at `http://localhost:8080` shows it live and lets you change links and requirements.

## Start here

1. **`SETUP_GUIDE_UI.md`**: set up the VM, unzip, start a run, and run the baseline and Tests 4a, 4b, 3 and 5 from the page. Follow it top to bottom.
2. **`DEMO_PRACTICE_GUIDE.md`**: practise on your own: more scenarios, the numbers to know, and likely questions.

## Folder layout

| Folder | What it is |
| --- | --- |
| `topology/` | `topo.py` (Mininet network, `linkset`/`linkshow`, starts the page) and `ui_server.py` (the page's web server) |
| `controller/` | `base_routes.py` (fixed rules), `monitor.py` (measurement), `adaptive.py` (requirement checks and rerouting) |
| `apps/` | `probe.py` (path probes), `udp_app.py` (traffic for classes A and C; class B uses iperf3) |
| `config/requirements.json` | Classes, limits and controller settings (the page edits it, the controller reloads it within 2 s) |
| `ui/index.html` | The web page |
| `logs/` | Run output |
| `backup-terminal-only/` | Older terminal-only version, only if the page version will not start (`FINAL_RUN_CHECKLIST.md` inside) |

Quick start, once the VM is set up (details in `SETUP_GUIDE_UI.md`):

```
cd ~/acn-project/controller && osken-manager base_routes.py monitor.py adaptive.py
```

```
cd ~/acn-project && sudo python3 topology/topo.py
```

Then open `http://localhost:8080` in Firefox inside the VM and click **Start probes + all classes**.
